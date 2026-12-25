"""方案分析记录：存档（不可修改）、重放、对比。

- 每次分析存一条记录：输入（日期、资源、目标、当时的客群权重全表）、用到的拜访记录编号及版本、每家八维与得分、
  关卡结果与未选原因、规则文件版本与哈希、求解输入与结果、分析时间。
- 有方案的分析生成即生效、计入投入；同一分析日期重新分析时，新方案替换旧方案（旧的标「已替换」、不计投入，记录仍可查）。
  空方案不能生效，只存诊断记录。
- 打开历史记录看的是快照：GET 不重算，客群权重改了也不改旧记录。
- 重放：用快照里的求解输入重新求解，结果哈希须与原结果一致。
- 只承诺新分析可重放；任意历史日期无法完全还原（拜访可以改、删）。
"""

from __future__ import annotations

import hashlib
import json
from datetime import date

from ..models import now

from sqlmodel import Session, select

from ..models import PlanAnalysis
from ..solver.round import RoundAction, RoundCandidate, RoundInput, solve_round
from . import analysis as svc
from . import work_items


def digest(data) -> str:
    return hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest()


STATUS_TEXT = {"effective": "生效", "replaced": "已替换", "diagnostic": "诊断记录（空方案，不生效）",
               "trial": "试算（和已生效方案的时间窗重叠，不生效）"}


def window_conflicts(session: Session, day: date, start: date, end: date) -> list[dict]:
    """本阶段时间窗和其他分析日期的生效方案重叠：写明和哪份冲突、重叠哪几天。同一分析日期的不算（那是替换）。"""
    out = []
    for o in session.exec(select(PlanAnalysis).where(PlanAnalysis.status == "effective", PlanAnalysis.as_of != day)
                          .order_by(PlanAnalysis.as_of, PlanAnalysis.id)).all():
        lo, hi = max(start, o.window_start), min(end, o.window_end)
        if lo <= hi:
            out.append({"analysis_id": o.id, "as_of": o.as_of.isoformat(), "goal": o.goal,
                        "window_start": o.window_start.isoformat(), "window_end": o.window_end.isoformat(),
                        "overlap_start": lo.isoformat(), "overlap_end": hi.isoformat(), "overlap_days": (hi - lo).days + 1,
                        "text": f"和第 {o.id} 次分析（{o.as_of}，生效，时间窗 {o.window_start} 至 {o.window_end}）"
                                f"重叠 {lo} 至 {hi}，共 {(hi - lo).days + 1} 天"})
    return out


def previous_effective(session: Session, day: date) -> PlanAnalysis | None:
    """上一次生效方案：分析日期早于 day 的最近一份。"""
    return session.exec(select(PlanAnalysis).where(PlanAnalysis.status == "effective", PlanAnalysis.as_of < day)
                        .order_by(PlanAnalysis.as_of.desc(), PlanAnalysis.id.desc())).first()


class ReplaceError(ValueError):
    """同一分析日期已有生效方案：替换要用户确认；已有行动反馈的生效方案不能替换。"""

    def __init__(self, code: str, message: str, plans: list[dict]):
        super().__init__(message)
        self.code, self.message, self.plans = code, message, plans


def replace_check(session: Session, day: date) -> dict:
    """同一天的生效方案：有没有、各有几条行动反馈。新分析会替换它们（生成即生效、同一阶段只记最新一份）。"""
    old = list(session.exec(select(PlanAnalysis).where(PlanAnalysis.status == "effective",
                                                       PlanAnalysis.as_of == day)).all())
    plans = []
    for o in old:
        s = work_items.analysis_summary(session, o)
        plans.append({"id": o.id, "as_of": o.as_of.isoformat(), "goal_label": svc.GOALS.get(o.goal, o.goal),
                      "dispatched": s["dispatched"], "fed_back": s["fed_back"]})
    return {"plans": plans, "fed_back": sum(p["fed_back"] for p in plans)}


def create(session: Session, day: date, resources: dict | None, goal: str,
           weights_override: dict | None = None, confirm_replace: bool = False) -> PlanAnalysis:
    data = svc.analyze(session, day, resources or {}, goal, weights_override)
    result, solve_input = data.pop("result"), data.pop("solve_input")
    prev = previous_effective(session, day)
    status = "effective" if result.get("items") else "diagnostic"
    # 时间窗和另一份已生效方案（不同分析日期）重叠：只存试算，不生效、不计投入、不替换任何方案（不论先后顺序）
    start, end = date.fromisoformat(data["window"]["start"]), date.fromisoformat(data["window"]["end"])
    conflicts = window_conflicts(session, day, start, end)
    if conflicts:
        data["conflict"] = conflicts
        if status == "effective":
            status = "trial"
    old = list(session.exec(select(PlanAnalysis).where(PlanAnalysis.status == "effective",
                                                       PlanAnalysis.as_of == day)).all()) if status == "effective" else []
    if old:
        chk = replace_check(session, day)
        names = "、".join(f"第 {p['id']} 次" for p in chk["plans"])
        if chk["fed_back"]:  # 已有执行反馈：替换会让反馈和方案对不上、已做的动作被重派，不允许
            raise ReplaceError("has_feedback", f"{day} 已有生效方案（{names}），其中 {chk['fed_back']} 条行动已经反馈，"
                               "不能替换。要调整请换一个分析日期（例如上一份方案时间窗结束后的第二天）。", chk["plans"])
        if not confirm_replace:
            raise ReplaceError("need_confirm", f"{day} 已有生效方案（{names}），还没有行动反馈。"
                               "继续生成会替换它：旧方案标「已替换」、不计投入，它下发的行动关闭。", chk["plans"])
    row = PlanAnalysis(
        as_of=day, goal=goal, resources=data["resources"],
        window_start=date.fromisoformat(data["window"]["start"]), window_end=date.fromisoformat(data["window"]["end"]),
        snapshot=data, solve_input=solve_input, result=result,
        input_hash=digest(solve_input), result_hash=digest(result),
        rules_version=data["rules"]["version"], rules_digest=data["rules"]["digest"],
        previous_id=prev.id if prev else None,
        status=status, replaces_id=old[-1].id if old else None,
    )
    session.add(row)
    session.flush()
    for o in old:  # 同一阶段只记最新一份
        o.status, o.replaced_by, o.replaced_at = "replaced", row.id, now()
        session.add(o)
        work_items.close_replaced(session, o, row)  # 旧方案还没反馈的行动关闭，已反馈的保留
    work_items.dispatch_plan(session, row)  # 生效方案与行动同一事务下发；试算、诊断不下发
    session.commit()
    session.refresh(row)
    return row


def replay(row: PlanAnalysis) -> dict:
    """用快照里的求解输入重新求解，和原结果比哈希。"""
    d = row.solve_input
    inp = RoundInput(goal=d["goal"], resources=d["resources"],
                     actions=[RoundAction(**a) for a in d["actions"]],
                     candidates=[RoundCandidate(**c) for c in d["candidates"]],
                     time_limit_seconds=d.get("time_limit_seconds", 5.0), extra=d.get("extra") or {})
    again = solve_round(inp)
    h, stored = digest(again), digest(row.result)
    ok = {"input": digest(d) == row.input_hash, "stored_result": stored == row.result_hash}
    return {"same": h == row.result_hash and all(ok.values()), "original_hash": row.result_hash,
            "replay_hash": h, "checks": ok, "result": again}


def item_key(it: dict) -> tuple[str, str]:
    return it["action_id"], it["customer_id"]


def summary(row: PlanAnalysis) -> dict:
    r = row.result or {}
    return {
        "id": row.id, "as_of": row.as_of.isoformat(), "goal": row.goal, "goal_label": svc.GOALS.get(row.goal, row.goal),
        "resources": row.resources, "window_start": row.window_start.isoformat(), "window_end": row.window_end.isoformat(),
        "customers": (r.get("totals") or {}).get("customers", 0), "cost_wan": (r.get("totals") or {}).get("cost_wan", 0),
        "empty": bool((row.snapshot or {}).get("empty")), "status": row.status,
        "status_text": STATUS_TEXT.get(row.status, row.status), "replaced_by": row.replaced_by,
        "replaces_id": row.replaces_id,
        "created_at": row.created_at, "rules_version": row.rules_version,
    }


def compare(a: PlanAnalysis, b: PlanAnalysis) -> dict:
    """两条记录并排对比：注明日期、目标、权重、规则是否变化；动作增减、资源和得分差。"""
    ia = {item_key(it): it for it in svc.items_with_info(a.result, a.snapshot)}
    ib = {item_key(it): it for it in svc.items_with_info(b.result, b.snapshot)}
    wa, wb = (a.snapshot or {}).get("weights", {}), (b.snapshot or {}).get("weights", {})
    weight_changes = [{"segment_id": s, "a": wa.get(s), "b": wb.get(s)} for s in sorted(set(wa) | set(wb))
                      if wa.get(s) != wb.get(s)]
    ta, tb = a.result.get("totals", {}), b.result.get("totals", {})
    usage = []
    for rid, ua in (a.result.get("usage") or {}).items():
        ub = (b.result.get("usage") or {}).get(rid, {})
        usage.append({"id": rid, "label": ua.get("label"), "unit": ua.get("unit"), "a": ua.get("used"), "b": ub.get("used"),
                      "a_cap": ua.get("cap"), "b_cap": ub.get("cap")})
    ca, cb = (a.snapshot or {}).get("customers", {}), (b.snapshot or {}).get("customers", {})
    moved = []
    for cid in sorted(set(ca) & set(cb)):
        if ca[cid].get("stage") != cb[cid].get("stage") or ca[cid].get("dims") != cb[cid].get("dims"):
            changed = [d for d in (cb[cid].get("dims") or {}) if (ca[cid].get("dims") or {}).get(d) != cb[cid]["dims"][d]]
            moved.append({"customer_id": cid, "name": cb[cid].get("name", ""),
                          "a_stage": f"{ca[cid].get('stage')} {ca[cid].get('stage_name', '')}".strip(),
                          "b_stage": f"{cb[cid].get('stage')} {cb[cid].get('stage_name', '')}".strip(),
                          "dims": [{"dim": d, "a": (ca[cid].get("dims") or {}).get(d), "b": cb[cid]["dims"][d]}
                                   for d in changed]})
    return {
        "a": summary(a), "b": summary(b),
        "same_goal": a.goal == b.goal, "same_rules": a.rules_digest == b.rules_digest,
        "rules": {"a": a.rules_version, "b": b.rules_version},
        "weight_changes": weight_changes,
        "removed": [ia[k] for k in sorted(ia.keys() - ib.keys())],
        "added": [ib[k] for k in sorted(ib.keys() - ia.keys())],
        "kept": [ib[k] for k in sorted(ia.keys() & ib.keys())],
        "totals": {"a": ta, "b": tb}, "usage": usage,
        "customers_new": sorted(set(cb) - set(ca)), "customers_gone": sorted(set(ca) - set(cb)),
        "moved": moved,
    }
