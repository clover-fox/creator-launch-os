"""方案分析：按分析日期取只读截面 → 按目标列候选 → 单阶段求解。

只读：不调用 recompute / tick，不派核实任务，不写资源账。
"""

from __future__ import annotations

import math
from dataclasses import asdict
from datetime import date, timedelta
from typing import Any

from sqlmodel import Session, select

from ..config import get_config
from ..models import Action, Customer, PhaseLimit, PlanAnalysis, Segment
from ..rules.qualification import Gap, _cmp, parse_cond
from ..solver.round import GOALS, RESOURCES, RoundAction, RoundCandidate, RoundInput, solve_round, use_of
from . import qualification as qual
from . import weights as seg_weights

HOLD_KINDS = ("归档", "暂停", "合规阻断")  # 主行动是这几类的客户整家不进方案
RESOURCE_FIELDS = ("days", "budget_wan", "person_days", "event_cap", "deep_cap")
RESOURCE_LABELS = {"days": "阶段天数", "budget_wan": "预算（万元）", "person_days": "全团队人天",
                   "event_cap": "活动上限", "deep_cap": "深度项上限"}


def default_resources(session: Session) -> dict:
    """首轮资源默认值：基础数据「资源上限」首轮那一行。"""
    row = session.get(PhaseLimit, "FIRST")
    if row is None:
        return {"days": 30, "budget_wan": None, "person_days": None, "event_cap": None, "deep_cap": None}
    return {"days": row.days, "budget_wan": row.budget_wan, "person_days": row.person_days_cap,
            "event_cap": row.event_cap, "deep_cap": row.deep_cap}


# 本轮资源都是硬上限，必须填；上限防止写错位数（也防止求解器整数溢出）
RESOURCE_MAX = {"days": 365, "budget_wan": 10000, "person_days": 10000, "event_cap": 1000, "deep_cap": 1000}
DAY_MIN, DAY_MAX = date(2020, 1, 1), date(2100, 12, 31)


def check_day(day: date) -> None:
    if not DAY_MIN <= day <= DAY_MAX:
        raise ValueError(f"分析日期要在 {DAY_MIN} 到 {DAY_MAX} 之间，现在是 {day}")


def clean_resources(raw: dict | None, session: Session) -> dict:
    """本轮资源：阶段天数 1–365；预算、人天、活动、深度项都是本轮硬上限，必须填（0 表示这一项本轮不用），不能留空当「不限」。
    请求里没给的项按首轮默认值。"""
    base = default_resources(session)
    out = {}
    for k in RESOURCE_FIELDS:
        label = RESOURCE_LABELS[k]
        v = (raw or {}).get(k, base.get(k))
        if v in ("", None):
            raise ValueError(f"{label}必须填写：本轮资源都是硬上限，不能留空")
        try:
            v = float(v)
        except (TypeError, ValueError, OverflowError):
            raise ValueError(f"{label}要填数字，现在是「{v}」") from None
        if not math.isfinite(v):
            raise ValueError(f"{label}要填数字")
        if k in ("days", "event_cap", "deep_cap") and not v.is_integer():
            raise ValueError(f"{label}要填整数")
        if v < 0:
            raise ValueError(f"{label}不能是负数")
        if k == "days" and not 1 <= v <= RESOURCE_MAX[k]:
            raise ValueError(f"阶段天数要在 1 到 {RESOURCE_MAX[k]} 天之间，现在是 {v:g}")
        if v > RESOURCE_MAX[k]:
            raise ValueError(f"{label}最多 {RESOURCE_MAX[k]}，现在是 {v:g}")
        out[k] = int(v) if k in ("days", "event_cap", "deep_cap") else round(v, 2)
    return out


def suggested_date(session: Session) -> date:
    """新分析的默认日期：最近一份生效方案时间窗结束后的第二天（下一轮），没有生效方案时用回放时钟。
    不落在已有生效方案的日期上，免得一点「开始分析」就替换已在执行的一轮。"""
    last = session.exec(select(PlanAnalysis).where(PlanAnalysis.status == "effective")
                        .order_by(PlanAnalysis.window_end.desc(), PlanAnalysis.id.desc())).first()
    return last.window_end + timedelta(days=1) if last else qual.clock(session)


def window(day: date, days: int) -> tuple[date, date]:
    """本阶段时间窗 [分析日期, 分析日期 + 阶段天数)，返回首日和末日。"""
    return day, day + timedelta(days=days - 1)


# ---------- 关卡、缺口的大白话 ----------


def gap_text(cfg, gp: Gap) -> str:
    short = lambda a: (cfg.actions[a].short or cfg.actions[a].name) if a in cfg.actions else a  # noqa: E731
    if gp.kind == "done":
        return f"缺前置：要先有{short(gp.name)}（{gp.name}）的行动反馈"
    if gp.kind == "chain_done":
        return f"缺前置：同一连锁的总部要先有{short(gp.name)}（{gp.name}）的行动反馈"
    if gp.kind == "org":
        return "只适用于总部" if gp.name == "hq" else "只适用于门店"
    if gp.kind == "fact":
        return f"「{cfg.facts.get(gp.name, {}).get('name', gp.name)}」还没确认"
    if gp.cond == "一手意向":
        return "下一步承诺只有转述，要一手来源确认"
    if gp.name == "C" and gp.have == -3:
        return "这个动作受排他或档期限制"
    spec = cfg.dims.get(gp.name)
    if spec is None:
        return gp.cond
    return f"{spec.name}要到「{spec.label(gp.need)}」（{gp.need} 级），现在 {gp.have} 级"


def stage_gap(cfg, st, stage_id: str) -> list[str]:
    """离某个阶段还差哪些维度（按 rules.yaml 的 stages）。"""
    stage = next((s for s in cfg.stages if s["id"] == stage_id), None)
    if stage is None or "all" not in stage:
        return []
    dims, facts = set(cfg.dims), set(cfg.facts)
    out = []
    for raw in stage["all"]:
        c = parse_cond(raw, dims, facts)
        if c.name == "M" and stage.get("m_actions"):
            have = max((st.m.get(a, 0) for a in stage["m_actions"]), default=0)
        else:
            have = st.dim(c.name)
        if not _cmp(have, c.op, c.value):
            spec = cfg.dims[c.name]
            out.append(f"{spec.name}到「{spec.label(c.value)}」（现在 {have} 级）")
    return out


def next_stage(cfg, current: str) -> dict | None:
    ids = [s["id"] for s in cfg.stages]
    if current not in ids:
        return None
    i = ids.index(current)
    return cfg.stages[i - 1] if i > 0 else None


# ---------- 生效方案、复盘暂停 ----------


def effective(session: Session, day: date) -> list[PlanAnalysis]:
    """分析日期不晚于 day 的生效方案。"""
    return list(session.exec(select(PlanAnalysis).where(PlanAnalysis.status == "effective", PlanAnalysis.as_of <= day)
                             .order_by(PlanAnalysis.as_of, PlanAnalysis.id)).all())


def busy_pairs(session: Session, day: date) -> dict:
    """生效方案里排过、时间窗还没结束的动作：这次不再排（已完成的另按完成记录挡）。
    同一分析日期的方案会被这次替换，不算。时间窗过了还没完成证据的，可以再排。"""
    out = {}
    for row in effective(session, day):
        if row.as_of == day or row.window_end < day:
            continue
        for it in (row.result or {}).get("items", []):
            out[(it["action_id"], it["customer_id"])] = (
                f"{row.as_of.month} 月 {row.as_of.day} 日的生效方案已排了这个动作，执行期到 "
                f"{row.window_end.month} 月 {row.window_end.day} 日还没结束，还没有行动反馈")
    return out


PAUSE_RULE_TEXT = {"all_enrolled": "入组客户全部", "ratio": "入组客户中达到比例的", "hq": "连锁总部"}


def review_report(session: Session, a: qual.Assessment) -> dict:
    """第 N 天复盘：现有客群规则（rules.yaml cohorts、services/qualification.py 的 cohort_review）在 D 日的判定。规则不改。"""
    day, start = a.ctx.as_of, qual.review_day(session)
    rows = []
    for sid, r in a.cohorts.items():
        if r["paused"]:
            verdict = "暂停"
        elif r["can_lock"]:
            verdict = "加码，可直接执行"
        elif r["can_suggest"]:
            verdict = "建议加码"
        else:
            verdict = "维持"
        rows.append({"segment_id": sid, "verdict": verdict, "enrolled": r["enrolled"], "achieved": r["achieved"],
                     "achievement_rate": r["achievement_rate"], "completed": r["completed"], "lost": r["lost"],
                     "blocked": r["blocked"], "paused": r["paused"], "covers": r["covers"],
                     "actual_cost": r["actual_cost"], "additional_budget": r["additional_budget"],
                     "basis": pause_basis(a, sid, r) if r["paused"] else ""})
    plans = sorted({(x["analysis_id"], x["as_of"].isoformat()) for x in qual.effective_spend(session, day, before=True)})
    return {"review_day": start.isoformat(), "is_review": day >= start, "cohorts": rows,
            "data_date": day.isoformat(),
            "spend_from": [{"id": i, "as_of": d} for i, d in plans],
            "source_text": (f"取数：截至 {day} 的拜访记录；投入按 {day} 之前生效的方案"
                            + (f"（{'、'.join(f'第 {i} 次 {d}' for i, d in plans)}）" if plans else "（没有）")
                            + "计，同一天之前生成、被这次替换的方案不计。")}


def pause_basis(a: qual.Assessment, sid: str, r: dict) -> str:
    rule = a.eng.cfg.cohorts[sid]["pause"]
    names = []
    for spec in rule.get("any_of", [rule]):
        if "lock_blocked" in spec:
            names.append(f"过不了{spec['lock_blocked']}的执行条件")
        elif "dim" in spec:
            dim = a.eng.cfg.dims[spec["dim"]]
            names.append(f"{dim.name}为「{dim.label(spec['eq'])}」")
    who = PAUSE_RULE_TEXT.get(rule["rule"], "")
    if rule["rule"] == "ratio":
        who = f"入组客户中至少 {int(rule['ratio'] * 100)}%"
    return f"{who}{'或'.join(names)}（{r['blocked']}/{r['enrolled']} 家触发）"


def paused_segments(session: Session, a: qual.Assessment, report: dict) -> dict[str, str]:
    """复盘判「暂停」的客群：以分析当天的复盘判定为准（按当天数据算，不看方案是否生效），这次分析不排这些客群。"""
    if not report["is_review"]:
        return {}
    day = a.ctx.as_of
    return {c["segment_id"]: f"{day.month} 月 {day.day} 日复盘判定暂停：{c['basis']}"
            for c in report["cohorts"] if c["paused"]}


# ---------- 候选 ----------


def steps(cfg) -> dict[str, str]:
    a = cfg.analysis or {}
    out = {aid: "first" for aid in a.get("first_step", [])}
    out.update({aid: "second" for aid in a.get("second_step", [])})
    return out


def goal_actions(cfg, goal: str) -> set[str]:
    a = cfg.analysis or {}
    return set(a.get("first_step" if goal == "screen" else "second_step", []))


def candidate_table(a: qual.Assessment, weights: dict, catalog: dict, goal: str,
                    busy: dict | None = None, paused: dict | None = None) -> tuple[list[dict], list[dict]]:
    """按目标列候选（动作, 客户）和没进候选的原因。busy：{(动作, 客户): 原因}，生效方案里还在执行期内的动作；
    paused：{客群: 原因}，复盘判定暂停的客群。"""
    cfg, gates = a.eng.cfg, a.decider.gates
    allowed = goal_actions(cfg, goal)
    dims, facts = set(cfg.dims), set(cfg.facts)
    close_conds = [parse_cond(x, dims, facts) for x in (cfg.analysis or {}).get("close_requires", [])]
    verify_dims = (cfg.analysis or {}).get("verify_dims", [])
    cands, blocked = [], []
    # 截面内还在抽取或抽取失败的拜访：这家客户的等级可能还没更新，单列「待抽取」
    waiting = {v["customer_id"] for v in a.cutoff.get("visits", []) if v.get("extract_state") in ("none", "running", "failed")}
    for cid in sorted(a.states):
        st, d = a.states[cid], a.decisions[cid]
        acts = [aid for aid in a.decider.actions_for(st) if aid in allowed and catalog.get(aid, {}).get("enabled", True)]
        if not acts:
            continue
        hold = ""
        if st.segment_id in (paused or {}):
            hold = f"客群「已暂停」：{paused[st.segment_id]}"
        elif st.customer_id in a.cutoff.get("excluded", []):
            hold = "已人工排除"
        elif d.kind in HOLD_KINDS:
            hold = f"主行动是「{d.label}」，整家不进方案"
        expired = {j.dim for j in st.expired}
        for aid in acts:
            reasons, kinds = [], []
            if hold:
                reasons.append(hold)
                kinds.append("暂停" if st.segment_id in (paused or {}) else "不进方案")
            elif (aid, cid) in a.ctx.done:
                reasons.append("这个动作已有行动反馈，不再重排")
                kinds.append("已反馈")
            elif st.dim("M", aid) >= 3:
                reasons.append("历史已做：客户明细原话写明这个动作已完成，不再重排")
                kinds.append("已反馈")
            elif (aid, cid) in (busy or {}):
                reasons.append(busy[(aid, cid)])
                kinds.append("执行中")
            elif aid in d.refused:
                reasons.append("客户明确拒绝过这个动作，出现新回应前不再排")
                kinds.append("客户拒绝")
            else:
                for g in gates.reserve(aid, st, a.ctx):
                    reasons.append(gap_text(cfg, g))
                    kinds.append("缺前置" if g.kind in ("done", "chain_done") else
                                 "过期" if g.kind == "dim" and g.name in expired else "缺证据")
                if goal in ("advance", "close") and st.b_blocked:
                    reasons.append("预算采购为「本周期无预算」，推进和成交先不投")
                    kinds.append("缺证据")
                if goal == "close":
                    for c in close_conds:
                        if not _cmp(st.dim(c.name), c.op, c.value):
                            spec = cfg.dims[c.name]
                            reasons.append(f"促成成交要{spec.name}到「{spec.label(c.value)}」，现在 {st.dim(c.name)} 级")
                            kinds.append("过期" if c.name in expired else "缺证据")
                if reasons and cid in waiting:
                    kinds.append("待抽取")
            raw = a.decider.rank(st, aid)
            w = seg_weights.weight_of(weights, st.segment_id)
            score = seg_weights.apply(raw, w)
            if not reasons and goal in ("advance", "close") and score <= 0:
                reasons.append(f"客户得分 {score:g} 不大于 0，先核实")
                kinds.append("缺证据")
            row = {"action_id": aid, "customer_id": cid, "customer_name": st.name, "segment_id": st.segment_id,
                   "stage": d.stage, "stage_name": d.stage_name, "kind": d.kind, "label": d.label}
            if reasons:
                blocked.append({**row, "reasons": reasons, "kinds": list(dict.fromkeys(kinds))})
                continue
            unknown = sum(1 for dim in cfg.dims if (st.dim(dim, aid) if dim == "M" else st.dim(dim)) == 0)
            # 下发到行动清单用：这一步要推动的维度、执行前还要核实的条件（做实这个动作的关卡缺口）
            conditions = list(dict.fromkeys(gap_text(cfg, g) for g in gates.lock(aid, st, a.ctx)))
            if goal == "screen":
                targets = [cfg.dims[x].name for x in verify_dims if x in cfg.dims
                           and (st.dim(x, aid) if x == "M" else st.dim(x)) <= 0]
            else:
                ahead = next_stage(cfg, d.stage) if goal == "advance" else cfg.stages[0]
                targets = [g.split("到「")[0] for g in (stage_gap(cfg, st, ahead["id"]) if ahead else [])]
            how = "八个维度相加，下一步承诺取这个动作的那一项"
            if w != seg_weights.DEFAULT:
                how += f"，得 {raw:g}，再乘客群权重 {w:g}"
            notes: list[str] = []
            if goal == "screen":
                notes = [t["question"] for t in d.tasks if t["dispatch"] and set(t["dims"]) & set(verify_dims)]
                if not notes:
                    unknown_names = [cfg.dims[x].name for x in verify_dims if x in cfg.dims
                                     and (st.dim(x, aid) if x == "M" else st.dim(x)) == 0]
                    notes = [f"核实{'、'.join(unknown_names)}"] if unknown_names else []
            elif goal == "advance":
                nxt = next_stage(cfg, d.stage)
                gap = stage_gap(cfg, st, nxt["id"]) if nxt else []
                notes = [f"进下一阶段「{nxt['name']}」还差：{'；'.join(gap)}"] if nxt and gap else (
                    [f"已满足「{nxt['name']}」的条件"] if nxt else ["已在最高阶段"])
            else:
                top = cfg.stages[0]
                gap = stage_gap(cfg, st, top["id"])
                lock = [gap_text(cfg, g) for g in gates.lock(aid, st, a.ctx)]
                notes = [f"离成交（{top['name']}）还差：{'；'.join(gap)}" if gap else f"已满足「{top['name']}」的条件"]
                if lock:
                    notes.append(f"{aid} 要做实还差：{'；'.join(dict.fromkeys(lock))}")
            cands.append({**row, "score": score, "raw_score": raw, "weight": w, "unknown": unknown,
                          "score_basis": f"客户得分 {score:g}（{how}）",
                          "dims": {dim: st.dim(dim, aid) if dim == "M" else st.dim(dim) for dim in cfg.dims},
                          "notes": notes, "target_dims": targets, "conditions": conditions})
    return cands, blocked


def goal_counts(a: qual.Assessment, weights: dict, catalog: dict, busy: dict | None = None,
                paused: dict | None = None) -> dict:
    """三个目标各有多少家可投客户（给 AI 推荐目标用）。"""
    out = {}
    for goal in GOALS:
        cands, _ = candidate_table(a, weights, catalog, goal, busy, paused)
        out[goal] = {"customers": len({c["customer_id"] for c in cands}), "pairs": len(cands)}
    return out


def catalog_rows(session: Session) -> list[dict]:
    return [a.model_dump(mode="json") for a in session.exec(select(Action).order_by(Action.id)).all()]


def round_input(goal: str, resources: dict, actions: list[dict], cands: list[dict]) -> RoundInput:
    cap = {"budget_wan": resources.get("budget_wan"), "person_days": resources.get("person_days"),
           "event_cap": resources.get("event_cap"), "deep_cap": resources.get("deep_cap")}
    return RoundInput(
        goal=goal, resources=cap,
        actions=[RoundAction(a["id"], a["name"], a["segment_id"], str(a["category"]), float(a["unit_cost_wan"]),
                             float(a["unit_person_days"]), None if a.get("count_cap") in (None, "") else int(a["count_cap"]))
                 for a in actions if a.get("enabled", True)],
        candidates=[RoundCandidate(c["action_id"], c["customer_id"], float(c["score"]), int(c["unknown"])) for c in cands],
        time_limit_seconds=get_config().solver.time_limit_seconds,
    )


RESOURCE_TEXT = {rid: (name, unit) for rid, (name, unit, _dec) in RESOURCES.items()}


def empty_reason(goal: str, cands: list[dict], blocked: list[dict], result: dict, counts: dict,
                 inp: RoundInput | None = None, visits: int | None = None) -> dict | None:
    """没出方案时写明原因和建议，和事实一致：没有拜访 / 没人过关 → 没有可投客户；有人过关但资源放不下 → 先补资源
    （这时不建议换目标：别的目标同样要用本阶段资源）。不出可生效的空方案。"""
    if result["items"]:
        return None
    others = [g for g in GOALS if g != goal and counts.get(g, {}).get("customers")]
    switch = (f"可以换成「{GOALS[others[0]]}」（有 {counts[others[0]]['customers']} 家可投）" if others
              else "三个目标都没有可投的客户，先去核实任务补证据")
    if visits == 0:
        return {"code": "no_visits", "text": "截至分析日期还没有任何拜访记录，没有可投的客户",
                "suggestion": "换一个更晚的分析日期，或先在「基础数据 › 客户明细」里记拜访"}
    if not cands:
        if goal == "close" and any(any(r.startswith("促成成交要") for r in b["reasons"]) for b in blocked):
            code, text = "goal_unmet", "没有可投的客户：没有客户满足促成成交的条件（预算采购、组织授权都要到 2 级）"
        else:
            code, text = "no_one_passes", f"没有可投的客户：截至分析日期，没有客户能过{GOALS[goal]}所用动作的关卡"
        return {"code": code, "text": text, "suggestion": switch}
    # 有人过关，但一个动作都放不下：写清哪几项资源不够
    short: dict[str, float] = {}
    need_text = ""
    if inp is not None:
        acts = {x.id: x for x in inp.actions}
        cheapest = None
        for c in cands:
            a = acts.get(c["action_id"])
            if a is None:
                continue
            use = use_of(a)
            lack = {rid: v for rid, v in use.items() if (cap := inp.resources.get(rid)) is not None and v > cap + 1e-9}
            if a.count_cap is not None and a.count_cap <= 0:
                lack["count"] = 1
            if cheapest is None or len(lack) < len(cheapest[1]):
                cheapest = (a, lack, use)
        if cheapest:
            a, lack, use = cheapest
            short = lack
            need_text = "、".join(f"{RESOURCE_TEXT[rid][0]} {v:g} {RESOURCE_TEXT[rid][1]}" for rid, v in use.items())
            need_text = f"例如 {a.id} {a.name}一次要 {need_text}"
    zero = [RESOURCE_TEXT[rid][0] for rid in RESOURCE_TEXT if inp is not None and inp.resources.get(rid) == 0]
    lack_names = [RESOURCE_TEXT[rid][0] for rid in short if rid in RESOURCE_TEXT]
    if "count" in short:
        lack_names.append("动作次数上限")
    text = (f"有 {len({c['customer_id'] for c in cands})} 家客户过了关，但本阶段资源放不下任何一个动作"
            + (f"：{'、'.join(lack_names)}不够" if lack_names else "")
            + (f"（{'、'.join(zero)}填的是 0）" if zero else ""))
    suggest = "先把本阶段资源补上" + (f"，{need_text}" if need_text else "") + "；换目标也一样要用这些资源"
    return {"code": "no_room", "text": text, "suggestion": suggest}


def clean_override(session: Session, raw: dict | None) -> dict[str, float]:
    """本次分析的客群权重局部覆盖：只影响这一次排方案，不改全局权重。客群要存在，权重按全局同样的范围校验。"""
    if not raw:
        return {}
    known = {s.id for s in seg_weights.segments(session)}
    out = {}
    for sid, w in raw.items():
        if sid not in known:
            raise ValueError(f"没有客群「{sid}」")
        try:
            out[sid] = seg_weights.validate(w)
        except seg_weights.WeightError as e:
            raise ValueError(f"客群 {sid}：{e}") from None
    return out


def analyze(session: Session, day: date, resources: dict, goal: str, weights_override: dict | None = None) -> dict:
    """一次分析：截面 → 候选 → 求解。返回全部快照数据（输入、截面、候选、未选原因、复盘判定、求解输入和结果）。只读。
    weights_override：本次局部覆盖的客群权重（一句话调方案用），不改全局权重，记进快照。"""
    if goal not in GOALS:
        raise ValueError("本轮目标只能是筛选意向、推进商机或促成成交")
    check_day(day)
    res = clean_resources(resources, session)
    a = qual.assess(session, day, snapshot=True)
    busy = busy_pairs(session, day)
    review = review_report(session, a)
    paused = paused_segments(session, a, review)
    override = clean_override(session, weights_override)
    weights = {**seg_weights.weights(session), **override}
    actions = catalog_rows(session)
    catalog = {x["id"]: x for x in actions}
    excluded = sorted(cid for cid in a.states if (c := session.get(Customer, cid)) is not None and c.excluded)
    a.cutoff["excluded"] = excluded
    cands, blocked = candidate_table(a, weights, catalog, goal, busy, paused)
    counts = goal_counts(a, weights, catalog, busy, paused)
    inp = round_input(goal, res, actions, cands)
    result = solve_round(inp)
    chosen = {(it["action_id"], it["customer_id"]) for it in result["items"]}
    by_pair = {(c["action_id"], c["customer_id"]): c for c in cands}
    item_info = {}
    for it in result["items"]:  # 求解结果原样存（重放比哈希），展示用的说明另存
        c = by_pair[(it["action_id"], it["customer_id"])]
        item_info[f"{it['action_id']}|{it['customer_id']}"] = {
            "customer_name": c["customer_name"], "stage": c["stage"], "stage_name": c["stage_name"],
            "notes": c["notes"], "score_basis": c["score_basis"], "raw_score": c["raw_score"], "weight": c["weight"],
            "target_dims": c["target_dims"], "conditions": c["conditions"]}
    covered = {it["customer_id"] for it in result["items"]}
    not_chosen = [{**c, "reasons": ["这家客户这次排了别的动作"] if c["customer_id"] in covered
                   else (result["unspent"]["reasons"] or ["按目标逐级比较后没排上"])}
                  for c in cands if (c["action_id"], c["customer_id"]) not in chosen]
    start, end = window(day, res["days"])
    cfg = a.eng.cfg
    return {
        "as_of": day.isoformat(), "goal": goal, "goal_label": GOALS[goal], "resources": res,
        "window": {"start": start.isoformat(), "end": end.isoformat()},
        "weights": {s.id: seg_weights.weight_of(weights, s.id) for s in session.exec(select(Segment)).all()},
        "weights_override": override,
        "rules": {"version": cfg.version, "digest": qual.rules_digest(a.eng)},
        "cutoff": a.cutoff,
        "evidence": [{"id": r.id, "version": r.version, "visit_id": r.visit_id} for r in a.evidence],
        "customers": {cid: {"name": st.name, "segment_id": st.segment_id, "stage": a.decisions[cid].stage,
                            "stage_name": a.decisions[cid].stage_name, "kind": a.decisions[cid].kind,
                            "label": a.decisions[cid].label, "rank": a.decider.rank(st),
                            "dims": {dim: st.dim(dim) for dim in cfg.dims}, "m": dict(st.m)}
                      for cid, st in sorted(a.states.items())},
        "actions": actions,
        "steps": steps(cfg),
        "candidates": cands, "blocked": blocked, "not_chosen": not_chosen, "item_info": item_info,
        "goal_counts": counts, "review": review, "paused_segments": paused,
        "solve_input": asdict(inp),
        "result": result,
        "empty": empty_reason(goal, cands, blocked, result, counts, inp, len(a.cutoff.get("visit_ids", []))),
    }


def items_with_info(result: dict, snapshot: dict) -> list[dict]:
    info = (snapshot or {}).get("item_info", {})
    return [{**it, **info.get(f"{it['action_id']}|{it['customer_id']}", {})} for it in (result or {}).get("items", [])]


GOAL_ORDER = ("close", "advance", "screen")  # 可投客户数相同时，越接近成交的目标越优先


def recommend(session: Session, day: date) -> dict:
    """按分析日期各目标的可投客户数给出建议目标（确定性规则）；AI 说明另见 ai/advisor.py。只读。"""
    check_day(day)
    a = qual.assess(session, day, snapshot=True)
    weights = seg_weights.weights(session)
    catalog = {x["id"]: x for x in catalog_rows(session)}
    a.cutoff["excluded"] = sorted(cid for cid in a.states if (c := session.get(Customer, cid)) is not None and c.excluded)
    review = review_report(session, a)
    counts = goal_counts(a, weights, catalog, busy_pairs(session, day), paused_segments(session, a, review))
    ranked = sorted(GOAL_ORDER, key=lambda g: (-counts[g]["customers"], GOAL_ORDER.index(g)))
    best = ranked[0] if counts[ranked[0]]["customers"] else None
    text = (f"「{GOALS[best]}」可投客户最多（{counts[best]['customers']} 家）" if best
            else "三个目标都没有可投的客户，先去核实任务补证据")
    return {"as_of": day.isoformat(), "counts": counts, "recommended": best, "reason": text,
            "is_review": review["is_review"], "review_day": review["review_day"]}


# ---------- 额度提醒（只提醒，不拦截） ----------


def quota(session: Session, row: PlanAnalysis) -> dict:
    """题目额度、已投入（其他生效方案）、本轮用量并列；超出标红提醒，不拦截。求解只校验本轮资源，不校验 90 天累计和跨轮额度。
    首轮（之前没有生效方案）另和题目首轮额度对照。"""
    limits = {p.id: p for p in session.exec(select(PhaseLimit)).all()}
    cap_of = lambda p, rid: None if p is None else {"budget_wan": p.budget_wan, "person_days": p.person_days_cap,  # noqa: E731
                                                     "event_cap": p.event_cap, "deep_cap": p.deep_cap}[rid]
    others = [x for x in qual.effective_spend(session) if x["analysis_id"] != row.id]
    earlier = [x for x in others if x["as_of"] < row.as_of]
    usage = (row.result or {}).get("usage") or {}
    first = not earlier
    lines = []
    for rid, (name, unit, dec) in RESOURCES.items():
        spent = round(sum(float((x["use"] or {}).get(rid, 0)) for x in others), dec)
        this = usage.get(rid, {}).get("used", 0) or 0
        total = round(spent + this, dec)
        cap_all = cap_of(limits.get("ALL"), rid)
        cap_first = cap_of(limits.get("FIRST"), rid)
        over_all = cap_all is not None and total > cap_all + 1e-9
        over_first = first and cap_first is not None and this > cap_first + 1e-9
        lines.append({"id": rid, "label": name, "unit": unit, "cap_all": cap_all, "cap_first": cap_first,
                      "spent": spent, "this": this, "total": total, "over_all": over_all, "over_first": over_first,
                      "over": over_all or over_first})
    warn = [f"{x['label']}：已投入 {x['spent']:g} + 本轮 {x['this']:g} = {x['total']:g} {x['unit']}，超过题目 90 天额度 {x['cap_all']:g}"
            for x in lines if x["over_all"]]
    warn += [f"{x['label']}：本轮 {x['this']:g} {x['unit']}，超过题目首轮额度 {x['cap_first']:g}" for x in lines if x["over_first"]]
    return {"lines": lines, "first_round": first, "counted": row.status == "effective",
            "other_plans": sorted({x["analysis_id"] for x in others}), "warnings": warn,
            "note": "仅校验本轮：排方案只按本轮资源卡上限，不校验 90 天累计和跨轮额度；这里只提醒，不拦截。"}
