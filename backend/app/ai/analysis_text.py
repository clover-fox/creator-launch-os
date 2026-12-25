"""方案分析的 AI 说明与目标推荐：只用分析记录的快照数据，输出先过数字溯源检查（grounding.py），
没连上 AI 或检查不通过时回退到确定性说明。"""

from __future__ import annotations

import json

from ..config import get_config
from ..models import PlanAnalysis
from ..services import analysis as svc
from .grounding import ungrounded
from .llm import LlmError, chat_text, is_configured
from .prompts import ANALYSIS_SYSTEM, RECOMMEND_SYSTEM

# 和页面事实矛盾的说法：空方案不会「都已排上」；三个目标页面上都能选
EMPTY_CONTRADICTIONS = ("都已排上", "都排上了")
GOAL_CONTRADICTIONS = ("不可选", "不能选", "无法选")


def _model() -> str:
    cfg = get_config().llm
    return cfg.providers[cfg.default_provider].model


def payload(row: PlanAnalysis) -> dict:
    """给 AI 的数据：全部取自快照，不读当前数据库。"""
    snap = row.snapshot or {}
    res = row.result or {}
    customers = snap.get("customers", {})
    dim_names = {"N": "需求匹配", "K": "关键人角色", "M": "下一步承诺", "P": "决策路径", "A": "组织授权",
                 "B": "预算采购", "D": "落地条件", "C": "竞争与限制"}
    items = []
    for it in svc.items_with_info(res, snap):
        c = customers.get(it["customer_id"], {})
        known = [f"{dim_names.get(d, d)} {v} 级" for d, v in (c.get("dims") or {}).items() if v]
        items.append({"动作": f"{it['action_id']} {it['action_name']}", "客户": f"{it['customer_id']} {it.get('customer_name', '')}",
                      "阶段": it.get("stage_name") or it.get("stage"), "花费(万)": it["unit_cost_wan"],
                      "客户得分": it["score"], "还不确定的方面数": it["unknown"],
                      "已知维度": known or ["都还不确定"], "核实问题或还差的条件": it.get("notes", [])})
    out = {
        "分析日期": row.as_of.isoformat(), "本轮目标": svc.GOALS.get(row.goal, row.goal),
        "本阶段资源": row.resources, "时间窗": f"{row.window_start} 至 {row.window_end}",
        "挑选顺序": [f"{x['name']}（{x['value']}）" for x in res.get("stages", [])],
        "方案": items,
        "合计": res.get("totals", {}),
        "资源用量": {u["label"]: f"已用 {u['used']} / 上限 {u['cap']}" for u in (res.get("usage") or {}).values()},
        "预算没花完": res.get("unspent", {}) if not snap.get("empty") else "没有出方案，见「没有出方案」",
        "没进候选的客户数": len({b["customer_id"] for b in snap.get("blocked", [])}),
        "没进候选的例子": [f"{b['action_id']}→{b['customer_id']}：{'；'.join(b['reasons'][:2])}" for b in snap.get("blocked", [])[:6]],
    }
    if snap.get("empty"):
        out["没有出方案"] = snap["empty"]
    if snap.get("conflict"):
        out["只存为试算"] = {"原因": "本阶段时间窗和已生效方案重叠，这次不生效、不计投入", "冲突": [c["text"] for c in snap["conflict"]]}
    review = snap.get("review") or {}
    if review.get("is_review"):
        out["第30天复盘判定"] = [f"{c['segment_id']}：{c['verdict']}，达标 {c['achieved']}/{c['enrolled']}，完成 {c['completed']}，"
                            f"失访 {c['lost']}，阻断 {c['blocked']}" + (f"，依据：{c['basis']}" if c.get("basis") else "")
                            for c in review.get("cohorts", [])]
    if snap.get("paused_segments"):
        out["已暂停的客群"] = snap["paused_segments"]
    return out


def rule_text(row: PlanAnalysis) -> str:
    """确定性说明（3–5 句）：AI 没连上或没通过数字核对时用。"""
    snap, res = row.snapshot or {}, row.result or {}
    goal = svc.GOALS.get(row.goal, row.goal)
    if snap.get("empty"):
        return f"这次以「{goal}」为目标没有出方案：{snap['empty']['text']}。{snap['empty']['suggestion']}。这条只存为诊断记录，不生效。"
    items = svc.items_with_info(res, snap)
    t = res.get("totals", {})
    trial = ""
    if snap.get("conflict"):
        trial = ("这次只存为试算，不生效、不计投入：本阶段时间窗"
                 + "；".join(c["text"] for c in snap["conflict"]) + "。要生效，请换一个不和生效方案重叠的分析日期或阶段天数。")
    parts = [f"这次以「{goal}」为目标，投给 {t.get('customers', 0)} 家客户，花 {t.get('cost_wan', 0)} 万、"
             f"{t.get('person_days', 0)} 人天：" + "；".join(f"{it['action_id']} {it['action_name']}→{it['customer_id']}" for it in items) + "。"]
    order = " → ".join(x["name"] for x in res.get("stages", []))
    parts.append(f"挑选顺序是{order}，每家客户这次最多一个动作。")
    unspent = res.get("unspent", {})
    if unspent.get("amount"):
        parts.append(f"还剩 {unspent['amount']} 万没花：{'；'.join(unspent.get('reasons', []))}。")
    paused = snap.get("paused_segments") or {}
    if paused:
        parts.append("已暂停的客群这次不排：" + "；".join(f"{k}（{v}）" for k, v in paused.items()) + "。")
    asks = [f"{it['customer_id']}：{it['notes'][0]}" for it in items if it.get("notes")]
    if asks:
        parts.append("需要人来确认：" + "；".join(asks[:3]) + "。")
    return trial + "".join(parts)


def explain(row: PlanAnalysis) -> dict:
    """返回 {text, source, model, checks}；不写库。"""
    data = payload(row)
    src = json.dumps(data, ensure_ascii=False, default=str)
    fallback = {"text": rule_text(row), "source": "rule", "model": "", "checks": []}
    if not is_configured("explain"):
        fallback["checks"] = ["AI 没连上，用规则说明"]
        return fallback
    try:
        text = chat_text("explain", ANALYSIS_SYSTEM, src)
    except LlmError:
        fallback["checks"] = ["AI 暂时不可用，以下是规则说明"]
        return fallback
    ug = ungrounded(text, src)
    if ug["numbers"] or ug["ids"]:
        fallback["checks"] = [f"AI 说明里有快照中找不到出处的数字或编号：{'、'.join(ug['numbers'] + ug['ids'])}，改用规则说明"]
        return fallback
    snap = row.snapshot or {}
    bad = [w for w in EMPTY_CONTRADICTIONS if w in text] if snap.get("empty") else []
    if snap.get("empty") and "no_room" == snap["empty"].get("code") and "换成" in text:
        bad.append("建议换目标（资源放不下时换目标也放不下）")
    if bad:
        fallback["checks"] = [f"AI 说明和事实不符（{'、'.join(bad)}），改用规则说明"]
        return fallback
    return {"text": text, "source": "ai", "model": _model(), "checks": ["数字和客户、动作编号都能在快照里找到出处"]}


def recommend(rec: dict) -> dict:
    """目标推荐的一两句话：AI 说明，失败回退规则说明。"""
    names = svc.GOALS
    data = {"分析日期": rec["as_of"], "各目标可投客户数": {names[g]: v["customers"] for g, v in rec["counts"].items()},
            "规则建议": names.get(rec["recommended"]) if rec["recommended"] else "暂无", "规则理由": rec["reason"]}
    src = json.dumps(data, ensure_ascii=False)
    if not is_configured("explain"):
        return {"text": rec["reason"], "source": "rule"}
    try:
        text = chat_text("explain", RECOMMEND_SYSTEM, src)
    except LlmError:
        return {"text": rec["reason"], "source": "rule"}
    ug = ungrounded(text, src)
    if ug["numbers"] or ug["ids"] or any(w in text for w in GOAL_CONTRADICTIONS):
        return {"text": rec["reason"], "source": "rule"}
    return {"text": text, "source": "ai"}
