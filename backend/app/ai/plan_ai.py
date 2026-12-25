"""方案分析的 AI 三项：审方案、复盘对照原话、一句话调方案。

共同规矩：
- 只读：不写库、不改方案、不派行动。接口走 GET 或只读 POST，不占写锁。
- 输入只取分析记录的冻结快照（证据按快照里的证据编号取，证据行按版本留档、不会被改写）。
- 模型只返回限定字段，服务端逐项核对客户、动作、证据编号、引文是否逐字存在；不通过就修一次，再不通过就降级。
- 全部可降级：模型没配置、超时、断网、格式错误都退回规则结果，页面照常。
"""

from __future__ import annotations

import json
import re
from datetime import date
from typing import Optional

from pydantic import BaseModel, Field
from sqlmodel import Session, select

from ..models import CustomerVisit, PlanAnalysis, QualEvidence, WorkItem
from ..services import analysis as svc
from ..services import qualification as qual
from ..services import weights as seg_weights
from .grounding import ungrounded
from .llm import LlmError, chat_json, is_configured

TASK = "explain"
STALE_DAYS = 30  # 最近一次拜访距分析日超过这么多天，算证据过旧
RISK_KINDS = ("证据过旧", "单一联系人", "原话与打分不符", "前置未满足")


def _dims_cfg():
    return qual.rules().dims


RULE_FALLBACK = "AI 暂时无法提供可靠说明，下面是规则结果"


# ---------- 审方案 ----------


def _evidence(session: Session, snap: dict) -> dict[str, list[QualEvidence]]:
    """快照里用到的证据，按客户分组（证据行按版本留档，取快照里记的那一版）。"""
    want = {(e["id"], e.get("version")) for e in snap.get("evidence", [])}
    ids = [i for i, _ in want]
    out: dict[str, list[QualEvidence]] = {}
    for i in range(0, len(ids), 500):
        for ev in session.exec(select(QualEvidence).where(QualEvidence.id.in_(ids[i:i + 500]))).all():
            if (ev.id, ev.version) in want or (ev.id, None) in want:
                out.setdefault(ev.customer_id, []).append(ev)
    return out


def _supporting(mine: list[QualEvidence], cust: dict, aid: str) -> list[QualEvidence]:
    """撑起这家现在各维度等级的证据：每个维度取等级等于快照等级的最新一条（下一步承诺取这个动作的）。
    被新证据顶替的旧证据不算，免得把已经过期、不再起作用的证据也报成风险。"""
    dims, m = cust.get("dims") or {}, cust.get("m") or {}
    out = []
    for d, level in dims.items():
        want = m.get(aid, 0) if d == "M" else level
        if not want:
            continue
        hits = [e for e in mine if e.dimension == d and e.value == want and (d != "M" or e.scope_key in ("", aid))]
        if hits:
            out.append(max(hits, key=lambda e: (e.fact_date or date.min, e.id)))
    return out


NO_ISSUE = ("无误", "没有问题", "无问题", "符合等级", "符合定义", "相符", "一致")


def rule_risks(session: Session, row: PlanAnalysis) -> tuple[list[dict], dict[str, list[QualEvidence]]]:
    """规则能直接算出的风险：最近拜访过旧、证据在行动截止前到期、只有一位联系人或联系人不详、高分只来自转述、执行前还差条件。"""
    snap, dims = row.snapshot or {}, _dims_cfg()
    evs = _evidence(session, snap)
    latest = (snap.get("cutoff") or {}).get("latest", {})
    customers = snap.get("customers", {})
    out = []
    for it in svc.items_with_info(row.result, snap):
        aid, cid = it["action_id"], it["customer_id"]
        base = {"action_id": aid, "customer_id": cid, "customer_name": it.get("customer_name", ""), "source": "rule"}
        mine = [e for e in evs.get(cid, []) if e.kind == "dim"]
        last = (latest.get(cid) or {}).get("last_contact")
        if last:
            gap = (row.as_of - date.fromisoformat(last)).days
            if gap > STALE_DAYS:
                out.append({**base, "kind": "证据过旧", "evidence_ids": [],
                            "quote": "", "text": f"最近一次拜访是 {last}，离分析日已 {gap} 天"})
        for e in _supporting(mine, customers.get(cid, {}), aid):
            if e.valid_until and e.valid_until < row.window_end:
                name = dims[e.dimension].name if e.dimension in dims else e.dimension
                out.append({**base, "kind": "证据过旧", "evidence_ids": [e.id], "quote": e.quote,
                            "text": f"{name}现在的等级靠这条证据，它 {e.valid_until} 到期，早于行动截止 {row.window_end}"})
        people = {(e.speaker or e.speaker_role).strip() for e in mine if (e.speaker or e.speaker_role).strip()}
        if not mine:
            pass
        elif not people:
            out.append({**base, "kind": "单一联系人", "evidence_ids": [], "quote": "",
                        "text": "联系人不详：证据里没写是谁说的"})
        elif len(people) == 1:
            out.append({**base, "kind": "单一联系人", "evidence_ids": [e.id for e in mine][:3], "quote": "",
                        "text": f"证据都来自同一位联系人（{next(iter(people))}）"})
        for e in mine:
            if e.value >= 2 and e.source_grade == "二手":
                name = dims[e.dimension].name if e.dimension in dims else e.dimension
                out.append({**base, "kind": "原话与打分不符", "evidence_ids": [e.id], "quote": e.quote,
                            "text": f"{name}打到 {e.value} 级，但只来自转述"})
        if it.get("conditions"):
            out.append({**base, "kind": "前置未满足", "evidence_ids": [], "quote": "",
                        "text": "执行前还差：" + "；".join(it["conditions"])})
    return out, evs


class AiRisk(BaseModel):
    action_id: str
    customer_id: str
    kind: str
    evidence_id: Optional[int] = None
    quote: str = ""
    text: str


class AiRisks(BaseModel):
    risks: list[AiRisk] = Field(default_factory=list)


REVIEW_SYSTEM = f"""你是消费电子公司的方案审核员。给你一份已排好的行动方案（冻结快照）和每家客户的证据原话、规则已算出的风险。
只标风险，不改方案，不建议换动作或换客户。
- 风险种类只能是：{"、".join(RISK_KINDS)}。
- 重点找「原话与打分不符」：证据原话的意思撑不起它的等级（例如只说"感兴趣"却打了承诺类高分）。
- 每条风险必须给 evidence_id 和 quote：quote 是这条证据原话里逐字摘出的一段（不改一个字，至少 4 个字）。
- 「前置未满足」只能复述规则已列出的缺口，不能自己新增。
- 不得说出给定数据里没有的人名、职务、日期、数字；联系人没写就说"不详"。
- 只列真有问题的；原话撑得起等级的不要列，不要写"此项无误""符合定义"之类的条目。
- 只输出 JSON：{{"risks": [{{"action_id": "R3", "customer_id": "C09", "kind": "...", "evidence_id": 12, "quote": "...", "text": "一句话说明"}}]}}。没有新发现就输出空列表。
"""


def _review_payload(row: PlanAnalysis, rules: list[dict], evs: dict) -> dict:
    snap, dims = row.snapshot or {}, _dims_cfg()
    items = []
    for it in svc.items_with_info(row.result, snap):
        cid = it["customer_id"]
        items.append({
            "action_id": it["action_id"], "customer_id": cid, "客户": it.get("customer_name", ""),
            "客户得分": it.get("score"),
            "证据": [{"evidence_id": e.id, "维度": dims[e.dimension].name if e.dimension in dims else e.dimension,
                    "等级": e.value, "等级说法": dims[e.dimension].label(e.value) if e.dimension in dims else "",
                    "原话": e.quote, "说话人": e.speaker or e.speaker_role or "不详", "来源": e.source_grade,
                    "日期": e.fact_date.isoformat() if e.fact_date else "不详"}
                   for e in evs.get(cid, []) if e.kind == "dim" and e.quote],
            "规则已算出的风险": [f"{r['kind']}：{r['text']}" for r in rules
                          if r["customer_id"] == cid and r["action_id"] == it["action_id"]],
        })
    return {"分析日期": row.as_of.isoformat(), "行动截止": row.window_end.isoformat(), "方案": items}


def check_risks(obj: AiRisks, row: PlanAnalysis, rules: list[dict], evs: dict, src: str) -> list[str]:
    """服务端逐项核对：客户和动作在方案里、种类合法、证据编号属于这家客户、引文逐字存在、前置只复述规则、说明无编外数字编号。"""
    pairs = {(it["action_id"], it["customer_id"]) for it in (row.result or {}).get("items", [])}
    rule_pre = {(r["action_id"], r["customer_id"]) for r in rules if r["kind"] == "前置未满足"}
    errors = []
    for i, r in enumerate(obj.risks):
        tag = f"第 {i + 1} 条（{r.action_id}→{r.customer_id}）"
        if (r.action_id, r.customer_id) not in pairs:
            errors.append(f"{tag}：方案里没有这个动作和客户")
            continue
        if r.kind not in RISK_KINDS:
            errors.append(f"{tag}：风险种类只能是 {'、'.join(RISK_KINDS)}")
        if r.kind == "前置未满足" and (r.action_id, r.customer_id) not in rule_pre:
            errors.append(f"{tag}：规则没算出这家有前置缺口，不能新增")
        mine = {e.id: e for e in evs.get(r.customer_id, [])}
        if r.evidence_id is None or r.evidence_id not in mine:
            errors.append(f"{tag}：证据编号 {r.evidence_id} 不是这家客户的证据")
        elif len(r.quote.strip()) < 4 or r.quote.strip() not in mine[r.evidence_id].quote:
            errors.append(f"{tag}：引文「{r.quote[:30]}」不是证据 {r.evidence_id} 原话里的逐字片段")
        ug = ungrounded(r.text, src)
        if ug["numbers"] or ug["ids"]:
            errors.append(f"{tag}：说明里有找不到出处的数字或编号 {'、'.join(ug['numbers'] + ug['ids'])}")
    return errors


def review_plan(session: Session, row: PlanAnalysis, use_ai: bool = True) -> dict:
    """AI 审方案：规则风险 + AI 找的原话与打分不符等风险。只标不改。"""
    rules, evs = rule_risks(session, row)
    out = {"risks": rules, "source": "rule", "checks": [], "rule_count": len(rules), "ai_count": 0}
    if not (row.result or {}).get("items"):
        out["checks"] = ["方案里没有动作，不用审"]
        return out
    if not use_ai:
        return out
    if not is_configured(TASK):
        out["checks"] = ["AI 没连上，下面是规则算出的风险"]
        return out
    data = _review_payload(row, rules, evs)
    src = json.dumps(data, ensure_ascii=False, default=str)
    try:
        obj, _meta = chat_json(TASK, REVIEW_SYSTEM, src, AiRisks, lambda o: check_risks(o, row, rules, evs, src))
    except LlmError:
        out["checks"] = [RULE_FALLBACK]
        return out
    names = {it["customer_id"]: it.get("customer_name", "") for it in svc.items_with_info(row.result, row.snapshot)}
    seen = {(r["action_id"], r["customer_id"], r["kind"], tuple(r["evidence_ids"])) for r in rules}
    ai = []
    for r in obj.risks:
        key = (r.action_id, r.customer_id, r.kind, (r.evidence_id,))
        if key in seen or r.kind == "前置未满足":  # 前置以规则为准，AI 复述的不重复列
            continue
        if any(w in r.text for w in NO_ISSUE) and not any(w in r.text for w in ("不符", "不相符", "不一致", "撑不起", "不足")):
            continue  # 模型把「没问题」也列了出来：不是风险，不显示
        seen.add(key)
        ai.append({"action_id": r.action_id, "customer_id": r.customer_id, "customer_name": names.get(r.customer_id, ""),
                   "kind": r.kind, "evidence_ids": [r.evidence_id], "quote": r.quote.strip(), "text": r.text,
                   "source": "ai"})
    out.update(risks=rules + ai, source="ai", ai_count=len(ai),
               checks=["AI 标的每条风险都核对过：动作和客户在方案里、证据编号属于这家、引文逐字出自原话"])
    return out


# ---------- 复盘对照原话 ----------


def _sum_dims(c: dict) -> int:
    return sum(int(v or 0) for v in (c.get("dims") or {}).values())


def review_rows(session: Session, row: PlanAnalysis) -> dict:
    """逐家列上一轮行动、本次截面内的反馈原话、进展（规则算）。只取上一生效方案下发的行动，本轮新写的反馈不混进来。"""
    snap = row.snapshot or {}
    prev = session.get(PlanAnalysis, row.previous_id) if row.previous_id else None
    if prev is None:
        return {"previous": None, "rows": [], "cohorts": [], "note": "这是第一轮，没有上一轮行动可复盘"}
    psnap, dims = prev.snapshot or {}, _dims_cfg()
    cut = set((snap.get("cutoff") or {}).get("visit_ids", []))
    used_ev = {e["id"] for e in snap.get("evidence", [])}
    items = {it.id: it for it in session.exec(select(WorkItem).where(WorkItem.kind == "plan",
                                                                     WorkItem.analysis_id == prev.id)).all()}
    visits = list(session.exec(select(CustomerVisit).where(CustomerVisit.work_item_id.in_(list(items) or [-1]))).all())
    by_item: dict[int, list[CustomerVisit]] = {}
    for v in visits:
        if v.id in cut:
            by_item.setdefault(v.work_item_id, []).append(v)
    evs = list(session.exec(select(QualEvidence).where(QualEvidence.visit_id.in_([v.id for v in visits] or [-1])))
               .all())
    ev_by_visit: dict[int, list[QualEvidence]] = {}
    for e in evs:
        if e.id in used_ev:
            ev_by_visit.setdefault(e.visit_id, []).append(e)
    cohort = {c["segment_id"]: c for c in (snap.get("review") or {}).get("cohorts", [])}
    order = [s["id"] for s in qual.rules().stages]  # 由高到低
    rows = []
    for it in svc.items_with_info(prev.result, psnap):
        aid, cid = it["action_id"], it["customer_id"]
        wi = next((w for w in items.values() if w.action_id == aid and w.customer_id == cid), None)
        fb = sorted(by_item.get(wi.id, []) if wi else [], key=lambda v: (v.last_contact or date.min, v.id))
        before, after = psnap.get("customers", {}).get(cid, {}), snap.get("customers", {}).get(cid, {})
        raw_b, raw_a = _sum_dims(before), _sum_dims(after) if after else None
        w_b = (psnap.get("weights") or {}).get(before.get("segment_id"), seg_weights.DEFAULT)
        w_a = (snap.get("weights") or {}).get(after.get("segment_id") or before.get("segment_id"), seg_weights.DEFAULT)
        changed = [{"dim": d, "name": dims[d].name if d in dims else d, "before": (before.get("dims") or {}).get(d, 0),
                    "after": (after.get("dims") or {}).get(d, 0)}
                   for d in (after.get("dims") or {}) if (before.get("dims") or {}).get(d, 0) != after["dims"][d]]
        m_b, m_a = (before.get("m") or {}).get(aid, 0), (after.get("m") or {}).get(aid, 0)
        quotes = [{"visit_id": v.id, "date": v.last_contact.isoformat() if v.last_contact else "",
                   "text": v.known_signal, "simulated": v.is_simulated,
                   "evidence": [{"id": e.id, "dim": e.dimension, "name": (dims[e.dimension].name if e.dimension in dims else e.dimension)
                                 + (f"（{e.scope_key}）" if e.dimension == "M" and e.scope_key else ""),
                                 "value": e.value, "quote": e.quote}
                                for e in ev_by_visit.get(v.id, []) if e.kind == "dim"]}
                  for v in fb]
        stage_b, stage_a = before.get("stage", ""), after.get("stage", "")
        move = ""
        if stage_a and stage_b and stage_a != stage_b and stage_a in order and stage_b in order:
            move = "升" if order.index(stage_a) < order.index(stage_b) else "降"
        # 进展按规则：没反馈 → 未反馈；反馈没抽出证据 → 证据不足（分差可能来自证据到期，不归到这次反馈）；
        # 阶段升降优先，同阶段再看客户分
        if not fb:
            progress = "未反馈"
        elif not any(q["evidence"] for q in quotes):
            progress = "证据不足"
        elif move == "升":
            progress = "有进展"
        elif move == "降":
            progress = "退步"
        elif raw_a is not None and raw_a > raw_b:
            progress = "有进展"
        elif raw_a is not None and raw_a < raw_b:
            progress = "分数下降"
        else:
            progress = "没有变化"
        c = cohort.get(after.get("segment_id") or before.get("segment_id"), {})
        rows.append({
            "action_id": aid, "action_name": it.get("action_name", ""), "customer_id": cid,
            "customer_name": it.get("customer_name", ""), "segment_id": before.get("segment_id", ""),
            "work_item_id": wi.id if wi else None, "fed_back": bool(fb), "progress": progress,
            "stage_before": before.get("stage_name", stage_b), "stage_after": after.get("stage_name", stage_a),
            "stage_move": move, "raw_before": raw_b, "raw_after": raw_a, "weight_before": w_b, "weight_after": w_a,
            "m_before": m_b, "m_after": m_a, "changed": changed, "quotes": quotes,
            "cohort_verdict": c.get("verdict", "") if (snap.get("review") or {}).get("is_review") else "",
            "summary": "", "summary_quote": "",
        })
    return {"previous": {"id": prev.id, "as_of": prev.as_of.isoformat(), "goal_label": svc.GOALS.get(prev.goal, prev.goal),
                         "window_end": prev.window_end.isoformat()},
            "rows": rows, "cohorts": (snap.get("review") or {}).get("cohorts", []),
            "is_review": bool((snap.get("review") or {}).get("is_review")),
            "unfed": [f"{r['action_id']}→{r['customer_id']}" for r in rows if not r["fed_back"]],
            "note": f"取数：上一轮（第 {prev.id} 次分析，{prev.as_of}）下发的行动，截至 {row.as_of} 的反馈拜访；"
                    "完成、升降、加码、暂停都按规则算，AI 只摘录反馈原话。"}


class AiLine(BaseModel):
    customer_id: str
    action_id: str
    quote: str


class AiLines(BaseModel):
    lines: list[AiLine] = Field(default_factory=list)


QUOTES_SYSTEM = """你是消费电子公司的复盘助手。给你上一轮每条行动、客户的反馈原话和规则算出的进展。
为每条已反馈的行动摘选最能说明本次执行情况的原话，优先选择本动作是否完成的表述。不要推测分差原因或评判是否一致。
- 进展、阶段升降、加码、暂停都由规则给出，你不能改，也不能给出不同的判断。
- quote 必须是这家客户反馈原话里逐字摘出的一段（不改一个字，至少 4 个字）。
- 不得说出给定数据里没有的人名、职务、日期、数字。
- 未反馈的行动不写。
- 只输出 JSON：{"lines": [{"customer_id": "C09", "action_id": "R4", "quote": "..."}]}
"""


def check_lines(obj: AiLines, rows: list[dict]) -> list[str]:
    fed = {(r["action_id"], r["customer_id"]): r for r in rows if r["fed_back"]}
    errors = []
    for i, ln in enumerate(obj.lines):
        tag = f"第 {i + 1} 条（{ln.action_id}→{ln.customer_id}）"
        r = fed.get((ln.action_id, ln.customer_id))
        if r is None:
            errors.append(f"{tag}：上一轮没有这条已反馈的行动")
            continue
        texts = [q["text"] for q in r["quotes"]]
        if len(ln.quote.strip()) < 4 or not any(ln.quote.strip() in t for t in texts):
            errors.append(f"{tag}：引文「{ln.quote[:30]}」不是这家反馈原话里的逐字片段")
    return errors


def _quote_comparison(row: dict, quote: str) -> str:
    """并列反馈、快照和动作承诺，写清评分依据，不把分差归因于摘录。"""
    parts = [f"原话「{quote}」"]
    if row["stage_move"]:
        parts.append(f"阶段从「{row['stage_before']}」到「{row['stage_after']}」")
    if row["raw_after"] is not None:
        parts.append(f"客户分 {row['raw_before']} → {row['raw_after']}")
    if row["changed"]:
        parts.append("、".join(f"{d['name']} {d['before']} → {d['after']}" for d in row["changed"]))
    parts.append(f"按阶段和客户分判定为「{row['progress']}」" if row["progress"] != "证据不足" else "本次反馈证据不足")
    parts.append(f"{row['action_id']} 承诺 {row['m_before']} → {row['m_after']} 级")
    return "。".join(parts) + "。"


def review_quotes(session: Session, row: PlanAnalysis, use_ai: bool = True) -> dict:
    out = review_rows(session, row)
    out["source"], out["checks"] = "rule", []
    fed = [r for r in out["rows"] if r["fed_back"]]
    if not use_ai or not fed:
        return out
    if not is_configured(TASK):
        out["checks"] = ["AI 没连上，下面逐条列原话、未反馈清单和分差"]
        return out
    data = [{"action_id": r["action_id"], "customer_id": r["customer_id"], "客户": r["customer_name"],
             "规则进展": r["progress"], "阶段": f"{r['stage_before']} → {r['stage_after']}",
             "反馈原话": [q["text"] for q in r["quotes"]],
             "抽出的证据": [f"{e['name']} {e['value']} 级：{e['quote']}" for q in r["quotes"] for e in q["evidence"]]}
            for r in fed]
    src = json.dumps(data, ensure_ascii=False)
    try:
        obj, _meta = chat_json(TASK, QUOTES_SYSTEM, src, AiLines, lambda o: check_lines(o, out["rows"]))
    except LlmError:
        out["checks"] = [RULE_FALLBACK]
        return out
    lines = {(ln.action_id, ln.customer_id): ln for ln in obj.lines}
    for r in out["rows"]:
        if (ln := lines.get((r["action_id"], r["customer_id"]))) is not None:
            # 只使用模型选择的逐字引文，和同一行动的快照并列，避免推断因果。
            r["summary_quote"] = ln.quote.strip()
            r["summary"] = _quote_comparison(r, r["summary_quote"])
    out["source"] = "ai"
    out["checks"] = ["AI 对照说明的引文都逐字出自反馈原话；进展由规则算，AI 没改"]
    return out


# ---------- 一句话调方案 ----------


ADJUSTABLE = ("budget_wan", "person_days", "event_cap", "deep_cap")  # 可调低的资源上限；阶段天数决定时间窗，不在此调


class AiAdjust(BaseModel):
    goal: Optional[str] = None
    weights: dict[str, float] = Field(default_factory=dict)
    resources: dict[str, float] = Field(default_factory=dict)
    unsupported: list[str] = Field(default_factory=list)


def _adjust_system(session: Session, row: PlanAnalysis) -> str:
    segs = "、".join(f"{s.id}（{s.name}）" for s in seg_weights.segments(session))
    res = "、".join(f"{k}（{svc.RESOURCE_LABELS[k]}，原上限 {row.resources.get(k)}）" for k in ADJUSTABLE)
    goals = "、".join(f"{k}（{v}）" for k, v in svc.GOALS.items())
    return f"""你把用户的一句话翻译成方案试算参数。只能调三类：
1. 本轮目标 goal：只能是 {goals}；
2. 客群权重 weights：客群编号 → 权重（{seg_weights.MIN:g} 到 {seg_weights.MAX:g}，一位小数），只影响这次试算。客群：{segs}；
3. 资源上限 resources：{res}。明确的目标数值都填入对应字段，包含超过原上限的数值，由系统拒绝调高。
用户提到的其他要求（指定某家客户、指定或新增某个动作、改规则、改日期、排除客群、动作偏好等）一律原样放进 unsupported，不得把排除客群翻译成调低权重。
没提到的参数不要写。只输出 JSON：{{"goal": null, "weights": {{}}, "resources": {{}}, "unsupported": []}}"""


def check_params(session: Session, row: PlanAnalysis, goal, weights: dict, resources: dict) -> tuple[dict, list[str]]:
    """校验调整参数；返回（可用参数, 被拒绝的原因）。不支持或越权的不进试算，原样告诉用户。"""
    rejected = []
    out = {"goal": None, "weights": {}, "resources": {}}
    if goal:
        if goal in svc.GOALS:
            if goal != row.goal:
                out["goal"] = goal
        else:
            rejected.append(f"本轮目标只能是{'、'.join(svc.GOALS.values())}，「{goal}」不支持")
    known = {s.id: s.name for s in seg_weights.segments(session)}
    base_w = (row.snapshot or {}).get("weights", {})
    for sid, w in (weights or {}).items():
        if sid not in known:
            rejected.append(f"没有客群「{sid}」，权重没调")
            continue
        try:
            v = seg_weights.validate(w)
        except seg_weights.WeightError as e:
            rejected.append(f"客群 {sid}：{e}")
            continue
        if v != base_w.get(sid, seg_weights.DEFAULT):
            out["weights"][sid] = v
    for k, v in (resources or {}).items():
        if k not in ADJUSTABLE:
            label = svc.RESOURCE_LABELS.get(k, k)
            rejected.append(f"「{label}」不能在这里调（只支持预算、人天、活动场次、深度评估次数的上限）")
            continue
        orig = float(row.resources.get(k, 0))
        try:
            v = float(v)
        except (TypeError, ValueError):
            rejected.append(f"{svc.RESOURCE_LABELS[k]}「{v}」不是数字")
            continue
        if v > orig + 1e-9:
            rejected.append(f"{svc.RESOURCE_LABELS[k]}只能调低，原上限 {orig:g}，不能改成 {v:g}")
        elif v < 0:
            rejected.append(f"{svc.RESOURCE_LABELS[k]}不能是负数")
        elif abs(v - orig) > 1e-9:
            out["resources"][k] = int(v) if k in ("event_cap", "deep_cap") and v == int(v) else v
    return out, rejected


def _plan_view(data: dict) -> dict:
    res = data["result"]
    return {"goal": data["goal"], "goal_label": data["goal_label"], "resources": data["resources"],
            "weights": data["weights"], "items": svc.items_with_info(res, data),
            "totals": res.get("totals", {}), "usage": res.get("usage", {}),
            "empty": data.get("empty")}


def adjust(session: Session, row: PlanAnalysis, text: str = "", goal: str | None = None,
           weights: dict | None = None, resources: dict | None = None) -> dict:
    """一句话（或参数表单）→ 本次试算参数差异 → 原参数与调整后并排试算。不存记录、不派行动、不改全局权重。"""
    source, checks, unsupported = "form", [], []
    if text.strip():
        if not is_configured(TASK):
            return {"source": "fallback", "checks": ["AI 没连上，这句话没法翻译成参数；原方案不变，请在下面的表单里直接调"],
                    "unsupported": [], "rejected": [], "params": None, "base": None, "trial": None}
        try:
            obj, _meta = chat_json(TASK, _adjust_system(session, row), text.strip(), AiAdjust)
        except LlmError:
            return {"source": "fallback", "checks": ["AI 暂时无法识别这次调整，原方案不变，请在下面的表单里直接调"],
                    "unsupported": [], "rejected": [], "params": None, "base": None, "trial": None}
        goal, weights, resources = obj.goal, obj.weights, obj.resources
        unsupported = [x for x in obj.unsupported if x.strip()]
        source = "ai"
    params, rejected = check_params(session, row, goal, weights or {}, resources or {})
    if source == "ai":
        # 模型可能把排除客群误译为最低权重，或只把调高预算放进 unsupported。
        for seg in seg_weights.segments(session):
            aliases = [seg.id, seg.name, seg.name[:2]]
            if any(re.search(r"(?:别排|不排|不要排|排除|去掉|剔除)\s*" + re.escape(a), text, re.I)
                   for a in aliases if a):
                params["weights"].pop(seg.id, None)
                rejected.append(f"不能直接排除{seg.name}，调低权重仍可能排入方案")
        for phrase in unsupported.copy():
            if "预算" in phrase and re.search("加到|上调|提高|增加|调高", phrase):
                unsupported.remove(phrase)
                if not any("预算" in reason for reason in rejected):
                    rejected.append(f"预算只能调低，原上限 {row.resources['budget_wan']:g} 万")
    if goal and goal == row.goal and source == "ai":
        checks.append(f"本轮目标本来就是{svc.GOALS[row.goal]}，不用改")
    out = {"source": source, "checks": checks, "unsupported": unsupported, "rejected": rejected, "params": params,
           "base": None, "trial": None}
    if not (params["goal"] or params["weights"] or params["resources"]):
        out["checks"].append("没有能调的参数，原方案不变")
        return out
    new_goal = params["goal"] or row.goal
    new_res = {**row.resources, **params["resources"]}
    override = {**((row.snapshot or {}).get("weights_override") or {}), **params["weights"]}
    try:
        base = svc.analyze(session, row.as_of, dict(row.resources), row.goal,
                           (row.snapshot or {}).get("weights_override") or None)
        trial = svc.analyze(session, row.as_of, new_res, new_goal, override or None)
    except ValueError as e:
        out["rejected"].append(str(e))
        return out
    session.rollback()  # 只读试算：保证不留任何改动
    out["base"], out["trial"] = _plan_view(base), _plan_view(trial)
    bi = {(x["action_id"], x["customer_id"]) for x in out["base"]["items"]}
    ti = {(x["action_id"], x["customer_id"]) for x in out["trial"]["items"]}
    out["added"] = sorted(f"{a}→{c}" for a, c in ti - bi)
    out["removed"] = sorted(f"{a}→{c}" for a, c in bi - ti)
    out["create"] = {"as_of": row.as_of.isoformat(), "goal": new_goal, "resources": new_res, "weights_override": override}
    # 能不能按调整生成：和原参数排出的动作一样就不用生成；同一天的生效方案已有反馈时不能替换
    from ..services import records

    chk = records.replace_check(session, row.as_of)
    out["replaces"] = chk["plans"]
    if not out["added"] and not out["removed"]:
        out["can_create"], out["create_note"] = False, "调整后排出的动作和原参数一样，不用重新生成"
    elif chk["fed_back"]:
        out["can_create"], out["create_note"] = False, (f"{row.as_of} 的生效方案已有 {chk['fed_back']} 条行动反馈，不能替换；"
                                                        "要按调整排，请换一个分析日期")
    else:
        out["can_create"], out["create_note"] = True, ("会替换同一天的生效方案（第 " + "、".join(str(p["id"]) for p in chk["plans"])
                                                       + " 次），它下发的行动关闭") if chk["plans"] else ""
    if not out["added"] and not out["removed"]:
        out["checks"].append("调整后排出的动作和原参数一样")
    if params["weights"] and new_goal == "screen":
        out["checks"].append("筛选意向不按客户得分排，调客群权重可能不改变结果")
    out["checks"].append("这是试算：没存记录、没派行动、没改全局权重；点「按调整生成」才走正常生成流程")
    return out
