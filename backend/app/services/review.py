"""第 30 天复盘：按客户分级的客群第 30 天规则判定 → 重排后续 60 天 → 对比原计划。

实际结果在证据台账和资源账登记，这里不再手工录入结果。
"""

from __future__ import annotations

from copy import deepcopy

from sqlmodel import Session

from ..models import Review, Scenario
from ..solver.engine import compare
from .planning import solve_scenario
from . import qualification as qual


def run_review(session: Session, base_scenario_id: int, name: str) -> Review:
    base = session.get(Scenario, base_scenario_id)
    if base is None:
        raise ValueError("基准场景不存在")
    if not base.result:
        solve_scenario(session, base)
    a = qual.recompute(session, "客群第 30 天复盘")
    if a.ctx.as_of < qual.review_day(session):
        raise ValueError("尚未到第 30 天复盘日")
    rule_results = [{"segment_id": sid, **report} for sid, report in a.cohorts.items()]
    ov = deepcopy(base.overrides or {})
    ov.pop("fixed_first", None)
    ov.pop("locks", None)
    ov.setdefault("settings", {})["qualification_review"] = True
    nxt = Scenario(
        name=f"{name}·调整后",
        description=f"基于「{base.name}」的首轮结果重排后续60天",
        base_scenario_id=base.id,
        overrides=ov,
        created_by="review",
    )
    session.add(nxt)
    session.commit()
    session.refresh(nxt)
    solve_scenario(session, nxt)
    review = Review(
        name=name,
        rule_results=rule_results,
        base_scenario_id=base.id,
        next_scenario_id=nxt.id,
    )
    session.add(review)
    session.commit()
    session.refresh(review)
    return review


def later_diff(session: Session, review: Review) -> dict:
    """只比较后续 60 天：原计划 vs 调整后，计算避免的投入。"""
    base = session.get(Scenario, review.base_scenario_id)
    nxt = session.get(Scenario, review.next_scenario_id)

    def later_only(res):
        res = deepcopy(res or {})
        res["items"] = [it for it in res.get("items", []) if it["period"] == "LATER"]
        res["segments"] = [s for s in res.get("segments", []) if s["period"] == "LATER"]
        return res

    diff = compare(later_only(base.result), later_only(nxt.result))
    avoided = [it for it in diff["removed"]]
    diff["avoided_cost_wan"] = round(sum(it["unit_cost_wan"] for it in avoided), 2)
    diff["added_cost_wan"] = round(sum(it["unit_cost_wan"] for it in diff["added"]), 2)
    return diff
