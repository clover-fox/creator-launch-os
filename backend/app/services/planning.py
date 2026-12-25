"""把数据库中的当前条件 + 场景改动转换为求解输入，并保存结果。"""

from __future__ import annotations

from copy import deepcopy
from datetime import date, datetime
from typing import Any

from sqlmodel import Session, select

from ..config import get_config
from ..models import now, Action, Customer, PhaseLimit, Scenario, Segment
from ..solver.engine import (
    ActionIn,
    CustomerIn,
    LimitIn,
    LockIn,
    PairValue,
    ReserveIn,
    SolveInput,
    solve,
)
from . import qualification as qual
from . import weights as seg_weights

HOLD_KINDS = ("归档", "暂停", "合规阻断")  # 主行动是这几类的客户整家不进方案


def build_input(session: Session, overrides: dict | None = None) -> SolveInput:
    ov = deepcopy(overrides or {})
    settings_ov = ov.get("settings", {})

    limits = {}
    for lim in session.exec(select(PhaseLimit)).all():
        d = lim.model_dump()
        d.update(ov.get("limits", {}).get(lim.id, {}))
        limits[lim.id] = LimitIn(
            id=lim.id,
            name=d["name"],
            budget_wan=d.get("budget_wan"),
            person_days_cap=d.get("person_days_cap"),
            event_cap=d.get("event_cap"),
            deep_cap=d.get("deep_cap"),
        )

    assessment = qual.assess(session)
    # 动作、单次花费、人天、次数上限只从基础数据（资源动作表）读
    rows = {a.id: a.model_dump() for a in session.exec(select(Action)).all()}

    actions = []
    for aid, d in rows.items():
        d = {**d, **ov.get("actions", {}).get(aid, {})}
        category = str(getattr(d["category"], "value", d["category"]))
        actions.append(
            ActionIn(
                id=aid,
                segment_id=d["segment_id"],
                name=d["name"],
                category=category,
                unit_cost_wan=float(d["unit_cost_wan"]),
                unit_person_days=float(d["unit_person_days"]),
                count_cap=d.get("count_cap"),
                enabled=bool(d.get("enabled", True)),
            )
        )

    cust_ov = ov.get("customers", {})
    # 客群权重：只在排方案时乘到客户得分上；试算场景不单独设权重，沿用正式权重
    weights = seg_weights.weights(session)
    segment_of = {}
    customers = []
    for c in session.exec(select(Customer)).all():
        cid = c.id
        co = cust_ov.get(cid, {})
        # 推进、采购等级取客户分级的 M、P；客户得分 = 八个维度直接相加 × 客群权重
        state = assessment.states[cid]
        decision = assessment.decisions.get(cid)
        engagement = {1: "INTENT", 2: "COMMITTED", 3: "VERIFIED"}.get(state.dim("M"), "PENDING")
        purchase = {1: "INTENT", 2: "VERIFIED"}.get(state.dim("P"), "PENDING")
        segment_of[cid] = c.segment_id
        score = seg_weights.apply(assessment.decider.rank(state), seg_weights.weight_of(weights, c.segment_id))
        excluded = bool(co.get("excluded", c.excluded))
        customers.append(
            CustomerIn(
                id=cid,
                segment_id=c.segment_id,
                score=0.0 if excluded else score,
                engagement=engagement,
                purchase=purchase,
                excluded=excluded,
                label=c.name,
                hold=f"主行动是「{decision.label}」，整家不进方案" if decision and decision.kind in HOLD_KINDS else "",
            )
        )

    locks = [
        LockIn(
            action_id=lk["action_id"],
            mode=lk.get("mode", "REQUIRE"),
            period=lk.get("period"),
            customer_id=lk.get("customer_id"),
            min_count=int(lk.get("min_count", 1)),
            max_count=int(lk.get("max_count", 0)),
        )
        for lk in ov.get("locks", [])
    ]
    cfg = get_config().solver
    rv = assessment.eng.cfg.verify_reserve  # 首轮核实预留，读 rules.yaml（题目没给，是我们补的假设）
    extra: dict = {"reserves": [ReserveIn(rv.id, rv.name, rv.period, dict(rv.consumption), rv.release)] if rv else []}
    from .versions import ledger_overrides

    for k, v in ledger_overrides(session).items():
        ov.setdefault(k, v)
    released = qual.released_reservations(session)
    counts = {row["action"]: int(row["extra"]) for row in assessment.eng.cfg.allocation["quota_additions"]}
    review = settings_ov.get("qualification_review", False)
    offers = {item["action_id"]: item["count"] for r in assessment.cohorts.values() for item in r["additional_actions"]}
    gates = assessment.decider.gates
    extra.update(qualification_pairs=[], pair_values={}, applicable=sorted(
        (action.id, cid) for action in actions for cid in assessment.states
        if all(gates.org_role(c.name, cid) for c in gates.org_conds(action.id))
    ))
    # 候选只来自客户分级预留关卡：适用对象、前置动作都在关卡里判断
    for action in actions:
        if action.count_cap is not None:
            if counts.get(action.id):
                locks.append(LockIn(action.id, "MAX", period="FIRST", max_count=action.count_cap))
            action.count_cap += counts.get(action.id, 0)
        if review:
            allowed = action.allowed_periods
            action.allowed_periods = ["LATER"] if allowed is None or "LATER" in allowed else []
            carried = sum(aid == action.id and p == "LATER" for aid, _, p in ov.get("fixed_items", []))
            locks.append(LockIn(action.id, "MAX", period="LATER", max_count=offers.get(action.id, 0) + carried))
        for cid, d in assessment.decisions.items():
            if d.budget_blocked and (action.id, cid, "LATER") not in {tuple(f) for f in ov.get("fixed_items", [])}:
                # B 为 -1：该客户后 60 天投入暂停新锁定，首轮动作和已锁定的承诺不受影响
                locks.append(LockIn(action.id, "FORBID", period="LATER", customer_id=cid))
            if action.id not in d.reservable:
                continue
            basis = qual.reservation_basis(assessment, action.id, cid)
            prior = released.get((action.id, cid))
            if prior and not qual.has_new_basis(prior.basis, basis):
                continue
            raw = assessment.decider.rank(assessment.states[cid], action.id)
            w = seg_weights.weight_of(weights, segment_of.get(cid, assessment.states[cid].segment_id))
            score = seg_weights.apply(raw, w)
            how = "八个维度相加，下一步承诺取这个动作的那一项"
            if w != seg_weights.DEFAULT:  # 权重 1.0 时说明文字与原来一致
                how += f"，得 {raw:g}，再乘客群权重 {w:g}"
            extra["qualification_pairs"].append((action.id, cid))
            extra["pair_values"][action.id, cid] = PairValue(
                score=score,
                basis=[f"已过「先占名额（预留）」的过关条件；客户得分 {score:g}（{how}）"],
                pending=[t["question"] for t in d.tasks if t["dispatch"]],
            )
        # 资源账已锁定 / 已发生的分配不再可预留，没有配对值。只补展示信息：客户得分记 0
        # （锁定是先行扣除的固定项，得分已在原批准版本计入，不重复计），不影响求解。
        for fa, fc, _ in ov.get("fixed_items", []):
            if fa != action.id or (fa, fc) in extra["pair_values"]:
                continue
            basis = ["资源账已锁定或已发生，先行扣除；客户得分已在原批准版本计入"]
            if fc in assessment.states and assessment.states[fc].dim("M", action.id) == -1:
                basis.append("客户已明确拒绝这个动作，列为建议解约，待方案审批")
            extra["pair_values"][fa, fc] = PairValue(score=0, basis=basis)
    extra["fixed_items"] = [tuple(x) for x in ov.get("fixed_items", [])]
    extra["offsets"] = {(p, rid): float(v) for p, rid, v in ov.get("offsets", [])}
    return SolveInput(**extra,
        limits=limits,
        actions=actions,
        customers=customers,
        locks=locks,
        cap_scope=settings_ov.get("cap_scope", cfg.action_cap_scope),
        time_limit_seconds=cfg.time_limit_seconds,
        segment_names={s.id: s.name for s in session.exec(select(Segment)).all()},
        fixed_first=[tuple(x) for x in ov["fixed_first"]] if ov.get("fixed_first") is not None else None,
    )


def solve_overrides(session: Session, overrides: dict | None = None) -> dict[str, Any]:
    return solve(build_input(session, overrides))


def solve_scenario(session: Session, scenario: Scenario) -> Scenario:
    result = solve_overrides(session, scenario.overrides)
    scenario.result = result
    scenario.solved_at = now()
    scenario.explanation = ""
    session.add(scenario)
    session.commit()
    session.refresh(scenario)
    return scenario


def describe_overrides(ov: dict) -> list[str]:
    """把场景改动翻译成中文要点，便于界面与 AI 引用。"""
    labels = {
        "budget_wan": "预算(万元)",
        "person_days_cap": "人天",
        "event_cap": "活动上限",
        "deep_cap": "深度项上限",
        "unit_cost_wan": "单次成本",
        "unit_person_days": "单次人天",
        "count_cap": "次数上限",
        "enabled": "启用",
    }
    out = []
    for lid, d in (ov.get("limits") or {}).items():
        for k, v in d.items():
            out.append(f"{'首轮30天' if lid == 'FIRST' else '90天'}{labels.get(k, k)}改为 {v}")
    for aid, d in (ov.get("actions") or {}).items():
        for k, v in d.items():
            out.append(f"{aid}{labels.get(k, k)}改为 {v}")
    for cid, d in (ov.get("customers") or {}).items():
        if d.get("excluded"):
            out.append(f"排除客户 {cid}")
        for k in ("engagement", "purchase", "score"):
            if k in d:
                out.append(f"{cid} {k} 改为 {d[k]}")
    for lk in ov.get("locks") or []:
        out.append(f"锁定：{lk}")
    for k, v in (ov.get("settings") or {}).items():
        out.append(f"设置 {k}={v}")
    if ov.get("fixed_first") is not None:
        out.append(f"冻结首轮已执行动作 {len(ov['fixed_first'])} 个")
    if ov.get("fixed_items"):
        out.append(f"资源账锁定/已发生 {len(ov['fixed_items'])} 项先行扣除")
    if ov.get("offsets"):
        out.append(f"资源账固定占用调整 {len(ov['offsets'])} 项")
    return out
