"""方案解读、场景对比说明、复盘报告。数字全部来自求解结果。"""

from __future__ import annotations

import json
from collections.abc import Iterator

from sqlmodel import Session

from ..models import Review, Scenario
from ..services import qualification as qual
from ..services.planning import describe_overrides
from ..services.review import later_diff
from ..solver.engine import compare
from .llm import stream_text
from .prompts import COMPARE_SYSTEM, EXPLAIN_SYSTEM, REVIEW_SYSTEM


def _count_by(res: dict, period: str, by: str) -> dict:
    lv = {"VERIFIED": "已核实", "COMMITTED": "已约定", "INTENT": "仅意向", "PENDING": "待核", "NONE": "无"}
    out: dict[str, list] = {}
    seen = set()
    for it in res.get("items", []):
        if it["period"] != period:
            continue
        if by == "action":
            k = f"{it['action_id']} {it['action_name']}"
            out.setdefault(k, []).append(it["customer_id"])
        elif it["customer_id"] not in seen:
            seen.add(it["customer_id"])
            out.setdefault(lv.get(it["purchase"], it["purchase"]), []).append(it["customer_id"])
    return {k: f"{len(v)}（{'、'.join(v)}）" for k, v in out.items()}


def summarize_result(res: dict | None) -> dict:
    if not res:
        return {"status": "未求解"}
    if not res.get("feasible"):
        return {"status": res.get("status"), "violations": res.get("violations"), "locks": res.get("locks")}

    lv = {"VERIFIED": "已核实", "COMMITTED": "已约定", "INTENT": "仅意向", "PENDING": "待核", "NONE": "无"}

    def items(period):
        return [
            f"{it['action_id']} {it['action_name']} → {it['customer_id']} {it['customer_label']}"
            f"（{it['unit_cost_wan']}万，推进{lv.get(it['engagement'], it['engagement'])}，"
            f"采购资格{lv.get(it['purchase'], it['purchase'])}）"
            for it in res["items"]
            if it["period"] == period
        ]

    def seg_counts(period):
        return [
            f"{s['segment_name']}：{s['count']}个动作/{s['cost_wan']}万"
            for s in res.get("segments", [])
            if s["period"] == period
        ]

    def usage(wid):
        u = res["usage"].get(wid, {})
        return {
            c["label"]: f"已用 {c['used']} / 上限 {c['cap']}（剩余 {c['remaining']}）"
            if c["cap"] is not None
            else f"已用 {c['used']}（不设上限）"
            for c in u.get("caps", {}).values()
        }

    return {
        "status": res["status"],
        "首轮方案": items("FIRST"),
        "首轮动作数": sum(1 for it in res["items"] if it["period"] == "FIRST"),
        "首轮按动作计次": _count_by(res, "FIRST", "action"),
        "首轮涉及客户（按采购资格，已去重）": _count_by(res, "FIRST", "purchase"),
        "首轮按客群": seg_counts("FIRST"),
        "后续60天预留方案": items("LATER"),
        "后续60天动作数": sum(1 for it in res["items"] if it["period"] == "LATER"),
        "后续60天按客群": seg_counts("LATER"),
        "首轮占用": usage("FIRST"),
        "90天占用": usage("ALL"),
        "瓶颈": res.get("binding", []),
        "瓶颈数": len(res.get("binding", [])),
        "首轮客户得分（八个维度相加再乘客群权重，一家客户只算一次）": res.get("totals", {}).get("first_score"),
        "后续60天客户得分": res.get("totals", {}).get("later_score"),
        "首轮花费(万)": res.get("totals", {}).get("first_cost_wan"),
        "90天花费(万)": res.get("totals", {}).get("total_cost_wan"),
        "锁定": res.get("locks", []),
        "被门槛挡住的组合数": len(res.get("blocked", [])),
    }


def _opportunity_digest(session: Session, customer_ids: set[str] | None = None) -> list[str]:
    """相关客户的客户分级结论：维度等级、阶段、主行动和待核实事项。"""
    a = qual.assess(session)
    out = []
    for cid in sorted(a.decisions):
        if customer_ids and cid not in customer_ids:
            continue
        b = qual.customer_brief(a, cid)
        known = [v for v in b["dimensions"].values() if not v.endswith("未知")]
        unknown = [v.split("：")[0] for v in b["dimensions"].values() if v.endswith("未知")]
        out.append(
            f"{cid} {b['name']}：{b['stage']}，{b['label']}；已知{'、'.join(known) or '无'}；"
            f"未知（不能说成已知）{'、'.join(unknown) or '无'}；"
            f"待核：{'、'.join(t['question'] + '（' + t['team'] + '负责）' for t in b['tasks']) or '无'}"
        )
    return out


def explain_scenario(session: Session, sc: Scenario) -> Iterator[str]:
    res = sc.result or {}
    ids = {it["customer_id"] for it in res.get("items", [])}
    payload = {
        "场景": sc.name,
        "条件改动": describe_overrides(sc.overrides or {}) or ["无（平台给定条件）"],
        "求解结果": summarize_result(res),
        "相关客户证据": _opportunity_digest(session, ids | {"C03"}),
    }
    return stream_text("explain", EXPLAIN_SYSTEM, json.dumps(payload, ensure_ascii=False, indent=1))


def explain_compare(session: Session, a: Scenario, b: Scenario) -> Iterator[str]:
    diff = compare(a.result or {}, b.result or {})
    payload = {
        "场景A": {"名称": a.name, "改动": describe_overrides(a.overrides or {}), "结果": summarize_result(a.result)},
        "场景B": {"名称": b.name, "改动": describe_overrides(b.overrides or {}), "结果": summarize_result(b.result)},
        "B相对A被删除的动作": [f"{x['period_label']} {x['action_id']} {x['action_name']}→{x['customer_id']}" for x in diff["removed"]],
        "B相对A新增的动作": [f"{x['period_label']} {x['action_id']} {x['action_name']}→{x['customer_id']}" for x in diff["added"]],
        "相关客户证据": _opportunity_digest(
            session, {x["customer_id"] for x in diff["removed"] + diff["added"]}
        ),
    }
    return stream_text("explain", COMPARE_SYSTEM, json.dumps(payload, ensure_ascii=False, indent=1))


def review_report(session: Session, review: Review) -> Iterator[str]:
    from .. models import Scenario as Sc

    nxt = session.get(Sc, review.next_scenario_id)
    diff = later_diff(session, review)
    payload = {
        "客群第30天指标": [
            f"{r['segment_id']}：达标 {r['achieved']}/{r['enrolled']}，完成 {r['completed']}，失访 {r['lost']}，"
            f"阻断 {r['blocked']}，" + ("暂停新锁定" if r.get("paused") else "可锁定加码" if r.get("can_lock")
                                     else "可建议加码" if r.get("can_suggest") else "待达标")
            + ("，建议增投 " + "、".join(f"{x['action_id']}×{x['count']}" for x in r["additional_actions"])
               if r.get("additional_actions") else "")
            for r in review.rule_results
        ],
        "调整后方案": summarize_result(nxt.result if nxt else None),
        "后续60天相对原计划删除的动作": [
            f"{x['action_id']} {x['action_name']}→{x['customer_id']}（{x['unit_cost_wan']}万）" for x in diff["removed"]
        ],
        "后续60天相对原计划新增的动作": [
            f"{x['action_id']} {x['action_name']}→{x['customer_id']}（{x['unit_cost_wan']}万）" for x in diff["added"]
        ],
        "删除动作合计金额(万)": diff["avoided_cost_wan"],
    }
    return stream_text("review", REVIEW_SYSTEM, json.dumps(payload, ensure_ascii=False, indent=1))
