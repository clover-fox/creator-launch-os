"""决策驾驶舱：各轮生效方案、执行结果、得分变化、下一步、阶段分布、各客群客户得分折线。只读，不依赖「今天」。

执行结果的判定（方案闭环定稿）：
- 某轮方案下发到行动清单的一个动作，业务员在这条行动上反馈过（关联的拜访），就算「有执行结果」；同客户的其他拜访、
  核实任务的反馈都不算。一轮全部动作有执行结果 = 已完成；部分 = 部分完成；都没有 = 未执行。
- 尚未完成抽取的反馈单列「待抽取」。抽取完成后按这个顺序判：
  否定：执行后出现 -1 等级（任一维度，或这个动作的下一步承诺），而分析时不是 -1；
  升级：执行后客户得分上升，或这个动作的下一步承诺升级；
  未答：没有升降，拜访原文写明未联系上、未回复、暂无回应等；
  不变：其余。
- 分析时的等级取该轮分析记录里存的快照；执行后的等级取本轮最后一次执行拜访当天的只读截面（第①步的截面能力）。

得分口径与全系统一致：八个维度相加（原始分）× 客群权重；折线图按拜访当天生效的权重算（见 weight_at）。
"""

from __future__ import annotations

from datetime import date

from sqlmodel import Session, select

from ..models import Customer, CustomerVisit, PlanAnalysis, Segment, SegmentWeightLog, WorkItem
from . import analysis as svc
from . import qualification as qual
from . import weights as seg_weights
from . import work_items

OUTCOMES = {"up": "升级", "same": "不变", "none": "未答", "neg": "否定", "pending": "待抽取"}
NO_ANSWER_TERMS = ("未联系上", "联系不上", "未回复", "没回复", "暂无回应", "无回应", "没有回应", "没来", "未答")
SIM_MARK = "模拟执行数据"
RULES_TEXT = [
    "有执行结果：这一轮下发到行动清单的动作，业务员在这条行动上反馈过（同客户的其他拜访、核实反馈不算）。",
    "待抽取：反馈还在抽取中或抽取失败，暂不判断等级变化。",
    "否定：执行后出现 -1 等级（任一维度，或这个动作的下一步承诺），而分析时不是 -1。",
    "升级：执行后客户得分上升，或这个动作的下一步承诺升级。",
    "未答：得分和下一步承诺都没变，拜访原文写明未联系上、未回复、暂无回应等。",
    "不变：其余情况。",
    "一轮全部动作有执行结果为已完成，部分有为部分完成，都没有为未执行。",
]


class Cutoffs:
    """按日期缓存只读截面。"""

    def __init__(self, session: Session):
        self.session, self.cache = session, {}

    def at(self, day: date) -> qual.Assessment:
        if day not in self.cache:
            self.cache[day] = qual.assess(self.session, day, snapshot=True)
        return self.cache[day]


def weight_history(session: Session) -> list[tuple[date, dict]]:
    """[(从哪天起, 整套权重)]：第一条是最早一次修改前的权重，之后每次保存一条。没有修改记录时只有当前权重。"""
    logs = list(session.exec(select(SegmentWeightLog).order_by(SegmentWeightLog.id)).all())
    if not logs:
        return [(date.min, seg_weights.weights(session))]
    return [(date.min, dict(logs[0].before))] + [(lg.created_at.date(), dict(lg.after)) for lg in logs]


def weight_at(history: list[tuple[date, dict]], day: date, segment_id: str) -> float:
    table = history[0][1]
    for start, t in history:
        if start <= day:
            table = t
    return seg_weights.weight_of(table, segment_id)


def state_view(a: qual.Assessment, cid: str) -> dict | None:
    st = a.states.get(cid)
    if st is None:
        return None
    return {"dims": {d: st.dim(d) for d in a.eng.cfg.dims}, "m": dict(st.m), "raw": a.decider.rank(st),
            "stage": a.decisions[cid].stage}


def _visit_text(v: CustomerVisit) -> str:
    return " ".join(x or "" for x in (v.known_signal, v.status, v.pending_item))


def classify(before: dict, after: dict, aid: str, visits: list[CustomerVisit], names: dict) -> tuple[str, list[str]]:
    """一个动作的执行结果和依据。before 取分析快照，after 取执行后截面。"""
    basis = []
    neg = [d for d, v in after["dims"].items() if v == -1 and before["dims"].get(d) != -1]
    if after["m"].get(aid) == -1 and before["m"].get(aid) != -1:
        neg.append(f"M({aid})")
    m0, m1 = before["m"].get(aid, 0), after["m"].get(aid, 0)
    if m1 != m0:
        basis.append(f"{names['M']}（{aid}）{m0}→{m1}")
    for d, v in after["dims"].items():
        if d != "M" and v != before["dims"].get(d, 0):
            basis.append(f"{names[d]} {before['dims'].get(d, 0)}→{v}")
    if after["raw"] != before["raw"]:
        basis.append(f"原始分 {before['raw']:g}→{after['raw']:g}")
    if neg:
        return "neg", basis or ["出现 -1 等级"]
    if after["raw"] > before["raw"] or m1 > m0:
        return "up", basis
    text = " ".join(_visit_text(v) for v in visits)
    hit = next((t for t in NO_ANSWER_TERMS if t in text), None)
    if hit and not basis:
        return "none", [f"等级没变，原文写「{hit}」"]
    return "same", basis or ["等级没变"]


def rounds(session: Session, cut: Cutoffs) -> list[dict]:
    rows = list(session.exec(select(PlanAnalysis).where(PlanAnalysis.status == "effective")
                             .order_by(PlanAnalysis.as_of, PlanAnalysis.id)).all())
    names = {d: c.name for d, c in qual.rules().dims.items()}
    linked: dict[tuple[int, str, str], list[CustomerVisit]] = {}
    plan_items = {w.id: w for w in session.exec(select(WorkItem).where(WorkItem.kind == "plan")).all()}
    for w_id, vs in work_items.feedback_of(session, list(plan_items)).items():
        w = plan_items[w_id]
        linked[(w.analysis_id, w.customer_id, w.action_id)] = [v for v in vs if v.last_contact]
    out = []
    for k, row in enumerate(rows, 1):
        snap = row.snapshot or {}
        customers = snap.get("customers", {})
        items = []
        for it in svc.items_with_info(row.result, snap):
            cid, aid = it["customer_id"], it["action_id"]
            seg = customers.get(cid, {}).get("segment_id") or it.get("segment_id")
            done = linked.get((row.id, cid, aid), [])
            entry = {"action_id": aid, "action_name": it.get("action_name"), "customer_id": cid,
                     "customer_name": it.get("customer_name") or customers.get(cid, {}).get("name", cid),
                     "segment_id": seg, "use": it.get("use", {}), "executed": bool(done),
                     "visit_dates": sorted({v.last_contact.isoformat() for v in done}),
                     "visits": len(done),
                     "simulated": any(v.is_simulated or SIM_MARK in (v.note or "") for v in done),
                     "late": any(v.last_contact > row.window_end for v in done),
                     "quotes": [{"visit_id": v.id, "date": v.last_contact.isoformat(), "text": v.known_signal} for v in done],
                     "outcome": None, "outcome_text": "未执行", "basis": ["这条行动还没有反馈"]}
            c0 = customers.get(cid)
            if any(v.extract_state != "done" for v in done):
                entry.update(outcome="pending", outcome_text=OUTCOMES["pending"],
                             basis=["反馈已保存，抽取尚未完成。抽取失败时可补抽或手动抽取。"])
            elif done and c0:
                before = {"dims": c0.get("dims", {}), "m": c0.get("m", {}), "raw": c0.get("rank", 0)}
                after = state_view(cut.at(done[-1].last_contact), cid)
                if after:
                    kind, basis = classify(before, after, aid, done, names)
                    entry.update(outcome=kind, outcome_text=OUTCOMES[kind],
                                 basis=[f"行动反馈 {'、'.join(entry['visit_dates'])}（共 {len(done)} 条）"] + basis)
            items.append(entry)
        n_done = sum(1 for it in items if it["executed"])
        status = "已完成" if items and n_done == len(items) else "部分完成" if n_done else "未执行"
        by_seg: dict[str, float] = {}
        for it in items:
            by_seg[it["segment_id"]] = round(by_seg.get(it["segment_id"], 0) + it["use"].get("budget_wan", 0), 2)
        counts = {key: sum(1 for it in items if it["outcome"] == key) for key in OUTCOMES}
        out.append({"round": k, "id": row.id, "as_of": row.as_of.isoformat(), "goal": row.goal,
                    "goal_label": svc.GOALS.get(row.goal, row.goal),
                    "window_start": row.window_start.isoformat(), "window_end": row.window_end.isoformat(),
                    "actions": len(items), "usage": {r: u["used"] for r, u in (row.result or {}).get("usage", {}).items()},
                    "budget_by_segment": by_seg, "status": status, "executed": n_done,
                    "outcomes": counts, "items": items})
    return out


def score_changes(session: Session, rds: list[dict], cut: Cutoffs, history) -> list[dict]:
    """执行后得分变化：每家排过动作、有执行结果的客户，第一次排上那轮分析时的得分 → 最后一次执行拜访后的得分（都乘当日权重）。"""
    first: dict[str, tuple[date, dict]] = {}
    last: dict[str, date] = {}
    for r in rds:
        row = session.get(PlanAnalysis, r["id"])
        for it in r["items"]:
            cid = it["customer_id"]
            if cid not in first:
                first[cid] = (row.as_of, (row.snapshot or {}).get("customers", {}).get(cid, {}))
            if it["visit_dates"] and it["outcome"] != "pending":
                last[cid] = max(last.get(cid, date.min), date.fromisoformat(it["visit_dates"][-1]))
    out = []
    for cid, day in last.items():
        d0, c0 = first[cid]
        after = state_view(cut.at(day), cid)
        if not after or not c0:
            continue
        seg = c0.get("segment_id", "")
        s0 = seg_weights.apply(c0.get("rank", 0), weight_at(history, d0, seg))
        s1 = seg_weights.apply(after["raw"], weight_at(history, day, seg))
        out.append({"customer_id": cid, "customer_name": c0.get("name", cid), "segment_id": seg,
                    "from_date": d0.isoformat(), "to_date": day.isoformat(),
                    "before": s0, "after": s1, "delta": round(s1 - s0, 3)})
    out.sort(key=lambda x: (-x["delta"], x["customer_id"]))
    return out


def score_lines(session: Session, cut: Cutoffs, history, segments: list[Segment]) -> dict:
    """各客群客户得分折线：每家客户每个拜访日期一个点（同一天多次拜访合并），按当天的截面和当天生效的权重算分，
    即当天最终得分；悬浮写当天拜访次数，以及相对前一个点的维度变化（当天各条拜访的变化合在一起）。"""
    names = {d: c.name for d, c in qual.rules().dims.items()}
    visits = sorted(session.exec(select(CustomerVisit).where(CustomerVisit.last_contact.is_not(None))).all(),
                    key=lambda v: (v.last_contact, v.id))
    customers = {c.id: c for c in session.exec(select(Customer)).all()}
    days: dict[tuple[str, date], list[CustomerVisit]] = {}
    for v in visits:
        if v.customer_id in customers:
            days.setdefault((v.customer_id, v.last_contact), []).append(v)
    prev: dict[str, dict] = {}
    series: dict[str, dict[str, dict]] = {s.id: {} for s in segments}
    for (cid, day), group in sorted(days.items(), key=lambda kv: (kv[0][1], kv[0][0])):
        c = customers[cid]
        view = state_view(cut.at(day), cid)
        if view is None:
            continue
        w = weight_at(history, day, c.segment_id)
        changes = []
        p = prev.get(cid)
        if p is None:
            changes.append("第一次记录")
        else:
            for d, val in view["dims"].items():
                if d != "M" and val != p["dims"].get(d, 0):
                    changes.append(f"{names[d]} {p['dims'].get(d, 0)}→{val}")
            for aid in sorted(set(view["m"]) | set(p["m"])):
                if view["m"].get(aid, 0) != p["m"].get(aid, 0):
                    changes.append(f"{names['M']}（{aid}）{p['m'].get(aid, 0)}→{view['m'].get(aid, 0)}")
        prev[cid] = view
        line = series.setdefault(c.segment_id, {}).setdefault(
            cid, {"customer_id": cid, "customer_name": c.name, "points": []})
        line["points"].append({"date": day.isoformat(), "visit_ids": [v.id for v in group], "visits": len(group),
                               "raw": view["raw"], "weight": w, "score": seg_weights.apply(view["raw"], w),
                               "changes": changes or ["等级没变"],
                               "simulated": any(v.is_simulated or SIM_MARK in (v.note or "") for v in group)})
    return {sid: sorted(lines.values(), key=lambda x: x["customer_id"]) for sid, lines in series.items()}


def stage_distribution(a: qual.Assessment | None, segments: list[Segment]) -> dict:
    cfg = qual.rules()
    stages = [{"id": s["id"], "name": s["name"]} for s in cfg.stages]
    rows = []
    for s in segments:
        counts = {st["id"]: 0 for st in stages}
        if a is not None:
            for cid, st in a.states.items():
                if st.segment_id == s.id:
                    counts[a.decisions[cid].stage] = counts.get(a.decisions[cid].stage, 0) + 1
        rows.append({"segment_id": s.id, "name": s.name, "counts": counts})
    return {"stages": stages, "rows": rows}


def build(session: Session) -> dict:
    cut = Cutoffs(session)
    history = weight_history(session)
    segments = seg_weights.segments(session)
    rds = rounds(session, cut)
    latest_visit = max((v.last_contact for v in session.exec(select(CustomerVisit)).all() if v.last_contact),
                       default=None)
    latest = cut.at(latest_visit) if latest_visit else None
    totals = {key: sum(r["outcomes"][key] for r in rds) for key in OUTCOMES}
    # 生效方案优先。还没有生效方案时保留近期诊断的复盘，远期诊断和试算不接管判定。
    if rds:
        last = session.get(PlanAnalysis, rds[-1]["id"])
    else:
        last = session.exec(select(PlanAnalysis).where(
            PlanAnalysis.status == "diagnostic", PlanAnalysis.as_of <= work_items.feedback_limit(session)
        ).order_by(PlanAnalysis.as_of.desc(), PlanAnalysis.id.desc())).first()
    review = ((last.snapshot or {}).get("review") or {}) if last else {}
    paused = (last.snapshot or {}).get("paused_segments", {}) if last else {}
    seg_names = {s.id: s.name for s in segments}
    board = work_items.list_view(session)
    counts = board["counts"]
    return {
        "rounds": rds,
        "outcome_labels": OUTCOMES, "outcome_rules": RULES_TEXT, "outcome_totals": totals,
        "score_changes": score_changes(session, rds, cut, history),
        "next": {"pending_questions": counts["by_kind"]["verify"]["open"],
                 "work_items": {"open": counts["open"], "overdue": counts["overdue"], "todo": counts["todo"],
                                "done": counts["done"], "plan_open": counts["by_kind"]["plan"]["open"],
                                "day": board["day"].isoformat()},
                 "paused": [{"segment_id": sid, "name": seg_names.get(sid, sid), "basis": basis}
                            for sid, basis in sorted(paused.items())],
                 "paused_as_of": last.as_of.isoformat() if last else None,
                 "review": {"analysis_id": last.id, "as_of": last.as_of.isoformat(), "status": last.status,
                            "is_review": bool(review.get("is_review")), "review_day": review.get("review_day"),
                            "verdicts": [{"segment_id": c["segment_id"], "name": seg_names.get(c["segment_id"], c["segment_id"]),
                                          "verdict": c["verdict"]} for c in review.get("cohorts", [])]} if last else None},
        "latest_visit": latest_visit.isoformat() if latest_visit else None,
        "stages": stage_distribution(latest, segments),
        "segments": [{"id": s.id, "name": s.name} for s in segments],
        "score_lines": score_lines(session, cut, history, segments),
        "analysis_dates": [{"date": r["as_of"], "round": r["round"], "goal_label": r["goal_label"]} for r in rds],
        "weights_note": "得分 = 八个维度相加（原始分）× 客群权重；权重取拜访当天生效的那一版（按客群权重修改记录）。",
    }


def advice_source(data: dict) -> dict:
    """给 AI 写一句话建议的数据：只用驾驶舱上显示的数字。"""
    last = data["rounds"][-1] if data["rounds"] else None
    return {
        "轮数": len(data["rounds"]),
        "最近一轮": {"分析日期": last["as_of"], "目标": last["goal_label"], "状态": last["status"],
                 "动作数": last["actions"], "有执行结果": last["executed"],
                 "执行结果": {OUTCOMES[k]: v for k, v in last["outcomes"].items()}} if last else None,
        "执行结果合计": {OUTCOMES[k]: v for k, v in data["outcome_totals"].items()},
        "得分上升最多": [{"客户": x["customer_id"], "变化": x["delta"]} for x in data["score_changes"][:3] if x["delta"] > 0],
        "待核问题数": data["next"]["pending_questions"],
        "已暂停客群": [p["name"] for p in data["next"]["paused"]],
    }


def rule_advice(data: dict) -> str:
    rds = data["rounds"]
    pending = data["next"]["pending_questions"]
    if not rds:
        return f"还没有生效方案：先去「方案分析」算第一轮；另有 {pending} 个待核问题可以先去问。"
    last = rds[-1]
    if last["status"] == "未执行":
        return (f"第 {last['round']} 轮（{last['as_of']}，{last['goal_label']}）的 {last['actions']} 个动作还没有执行结果："
                f"先按方案去做，把结果记进客户明细。")
    up = last["outcomes"]["up"]
    paused = "、".join(p["name"] for p in data["next"]["paused"])
    text = (f"第 {last['round']} 轮 {last['actions']} 个动作里 {last['executed']} 个有执行结果、{up} 个升级："
            f"选更晚的分析日期算下一轮，做完前一步的客户可以排下一步")
    if paused:
        text += f"；{paused}已暂停，不再排"
    return text + f"。另有 {pending} 个待核问题。"
