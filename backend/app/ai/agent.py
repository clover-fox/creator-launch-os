"""AI 决策助手：通过工具调用操作系统（查数据、看分析记录、试算、对比），数字只来自工具结果。"""

from __future__ import annotations

import json
import re
from datetime import date
from collections.abc import Iterator
from typing import Any

from sqlmodel import Session, select

from ..config import get_config
from ..models import Action, PhaseLimit, PlanAnalysis, QualEvidence, QualEvidenceStatus, Scenario, Segment, VerificationTask, TaskStatus
from ..services import analysis as analysis_svc
from ..services import qualification as qual
from ..services import records
from . import analysis_text
from ..services.planning import solve_scenario
from .grounding import ungrounded
from .llm import LlmError, chat
from .prompts import AGENT_SYSTEM

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "get_conditions",
            "description": "查看当前资源上限、资源动作（成本、人天、次数上限，都来自基础数据）、各动作的客户分级关卡（适用对象、前置动作、排入条件与执行条件）。资源上限每轮独立，方案生成即计入投入",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_opportunities",
            "description": "列出客户分级结果：八个维度等级、阶段、主行动、可排进方案的动作、待核实事项。可按客群过滤",
            "parameters": {
                "type": "object",
                "properties": {"segment_id": {"type": "string", "description": "E01/E02/E03，可省略"}},
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_customer",
            "description": "查看单个客户的客户分级判定、分级证据（含原文引用、等级、来源）和核实任务",
            "parameters": {
                "type": "object",
                "properties": {"customer_id": {"type": "string"}},
                "required": ["customer_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_analyses",
            "description": "列出方案分析记录（分析日期、目标、状态：生效 / 已替换 / 诊断记录、客户数、花费）和生效方案已投入合计",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_analysis",
            "description": "查看一条分析记录的快照：方案明细、资源用量、挑选顺序、预算没花完的原因、没排上的原因、第 30 天复盘判定、和上一次生效方案的对比",
            "parameters": {"type": "object", "properties": {"analysis_id": {"type": "integer"}}, "required": ["analysis_id"]},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "try_analysis",
            "description": "试算（不存档、不生效）：按给定分析日期、本轮目标和本阶段资源算一次方案，回答“如果预算砍到 12 万会怎样”这类问题。"
                           "没给的资源用基础数据首轮那一行。要正式生效，请用户到「方案分析」页去分析",
            "parameters": {
                "type": "object",
                "properties": {
                    "as_of": {"type": "string", "description": "分析日期 YYYY-MM-DD；不给就用判定日"},
                    "goal": {"type": "string", "enum": ["screen", "advance", "close"],
                             "description": "screen 筛选意向 / advance 推进商机 / close 促成成交"},
                    "resources": {"type": "object", "description": "可含 days、budget_wan、person_days、event_cap、deep_cap"},
                },
                "required": ["goal"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "compare_analyses",
            "description": "对比两条分析记录：日期、目标、权重、规则是否变化，B 新加的、不再排的动作，花费和资源变化，两次之间客户阶段的变化",
            "parameters": {"type": "object", "properties": {"a_id": {"type": "integer"}, "b_id": {"type": "integer"}},
                           "required": ["a_id", "b_id"]},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_pending_verifications",
            "description": "查询已反馈、未完成的数量，列出行动清单里未完成的行动（方案动作和核实任务：要做什么、问谁、截止、是否逾期）",
            "parameters": {"type": "object", "properties": {}},
        },
    },
]


def baseline(session: Session) -> Scenario:
    sc = session.exec(select(Scenario).order_by(Scenario.id)).first()
    if sc is None:
        sc = Scenario(name="基准方案", created_by="system")
        session.add(sc)
        session.commit()
        session.refresh(sc)
    if not sc.result:
        solve_scenario(session, sc)
    return sc


def classify_changes(d: dict) -> dict:
    """把逐期的增删配对成"推迟/提前/取消/新增"，避免模型自己推断移动方向而说反。"""
    key = lambda x: (x["action_id"], x["customer_id"])  # noqa: E731
    fmt = lambda x: f"{x['action_id']} {x['action_name']}→{x['customer_id']}（{x['unit_cost_wan']}万）"  # noqa: E731
    rem = {p: [x for x in d["removed"] if x["period"] == p] for p in ("FIRST", "LATER")}
    add = {p: [x for x in d["added"] if x["period"] == p] for p in ("FIRST", "LATER")}
    used: set[tuple[int, str]] = set()

    def pair(src, dst):
        out, pool = [], list(dst)
        for x in src:
            for y in pool:
                if key(x) == key(y):
                    out.append(fmt(x))
                    used.add((id(x), "r"))
                    used.add((id(y), "a"))
                    pool.remove(y)
                    break
        return out

    later = pair(rem["FIRST"], add["LATER"])
    earlier = pair(rem["LATER"], add["FIRST"])
    left = lambda xs, t: [fmt(x) for x in xs if (id(x), t) not in used] or ["无"]  # noqa: E731
    return {
        "从首轮推迟到后续60天": later or ["无"],
        "从后续60天提前到首轮": earlier or ["无"],
        "首轮取消（B中90天内都不再安排）": left(rem["FIRST"], "r"),
        "后续60天取消（B中90天内都不再安排）": left(rem["LATER"], "r"),
        "首轮新增（A中没有）": left(add["FIRST"], "a"),
        "后续60天新增（A中没有）": left(add["LATER"], "a"),
    }


def run_tool(session: Session, name: str, args: dict) -> tuple[Any, dict | None]:
    """执行工具，返回 (给模型的结果, 给界面的附加信息)。"""
    if name == "get_conditions":
        gates = qual.rules().actions
        return {
            "limits": [l.model_dump() for l in session.exec(select(PhaseLimit)).all()],
            "actions": [a.model_dump(mode="json") for a in session.exec(select(Action)).all()],
            "segments": [s.model_dump() for s in session.exec(select(Segment)).all()],
            "关卡": {aid: {"排入条件": g.reserve, "执行条件": g.lock} for aid, g in gates.items()},
            "关卡说明": "org:hq 表示只适用于总部，org:store 只适用于门店；done:/chain_done: 为前置动作（同一客户 / 同一连锁已完成）",
        }, None
    if name == "list_opportunities":
        seg = args.get("segment_id")
        a = qual.assess(session)
        out = [b for cid in sorted(a.decisions) if (b := qual.customer_brief(a, cid)) and (not seg or b["segment_id"] == seg)]
        by_seg: dict[str, list[str]] = {}
        for o in out:
            by_seg.setdefault(o["segment_id"], []).append(o["customer_id"])
        return {
            "说明": "客户分级按证据判定八个维度，动作能不能排进方案由关卡的排入条件决定；没有金额或概率",
            "判定日": a.ctx.as_of.isoformat(),
            "客户数": len(out),
            "各客群客户数": {k: f"{len(v)}（{'、'.join(v)}）" for k, v in by_seg.items()},
            "客户": out,
        }, None
    if name == "get_customer":
        cid = args["customer_id"]
        a = qual.assess(session)
        p = qual.customer_brief(a, cid)
        if not p:
            return {"error": f"客户 {cid} 不存在"}, None
        cfg = a.eng.cfg
        evs = session.exec(select(QualEvidence).where(QualEvidence.customer_id == cid,
                                                      QualEvidence.status == QualEvidenceStatus.ACTIVE)).all()
        tasks = session.exec(select(VerificationTask).where(VerificationTask.customer_id == cid,
                                                            VerificationTask.status != TaskStatus.CANCELLED)).all()
        plan = session.exec(select(PlanAnalysis).where(PlanAnalysis.status == "effective")
                            .order_by(PlanAnalysis.as_of.desc(), PlanAnalysis.id.desc())).first()
        in_plan = [f"{plan.as_of} 生效方案：{it['action_id']} {it['action_name']}"
                   for it in (plan.result if plan else {}).get("items", []) if it["customer_id"] == cid]
        blocked = [f"{b['action_id']}：{'；'.join(b['reasons'])}" for b in ((plan.snapshot if plan else {}) or {}).get("blocked", [])
                   if b["customer_id"] == cid]
        return {
            "客户分级": p,
            "当前生效方案中的安排": in_plan or ["当前生效方案没给这家客户安排动作（或还没有生效方案）"],
            "被门槛挡住的动作": blocked or ["无"],
            "evidence": [
                {"等级": qual.evidence_view(e, cfg)["level_label"], "范围": qual.evidence_view(e, cfg)["scope_label"],
                 "quote": e.quote, "speaker_role": e.speaker_role or e.speaker or "原文未写明",
                 "source_type": e.source_type, "回放样本": e.origin == "fixture",
                 "source_grade": e.source_grade, "fact_date": e.fact_date.isoformat() if e.fact_date else None}
                for e in evs
            ],
            "tasks": [{"question": t.question, "ask_role": t.ask_role, "status": t.status} for t in tasks],
        }, {"customer_id": cid}
    if name == "list_analyses":
        rows = session.exec(select(PlanAnalysis).order_by(PlanAnalysis.id.desc())).all()
        spend = qual.effective_spend(session)
        return {"记录": [records.summary(r) for r in rows],
                "生效方案已投入(万)": round(sum(x["cost_wan"] for x in spend), 2)}, None
    if name == "get_analysis":
        row = session.get(PlanAnalysis, int(args["analysis_id"]))
        if row is None:
            return {"error": "分析记录不存在"}, None
        out = {"编号": row.id, "状态": records.STATUS_TEXT.get(row.status, row.status), **analysis_text.payload(row)}
        prev = session.get(PlanAnalysis, row.previous_id) if row.previous_id else None
        if prev:
            d = records.compare(prev, row)
            out["和上一次生效方案比"] = _diff_text(d)
        return out, {"analysis_id": row.id}
    if name == "try_analysis":
        day = date.fromisoformat(args["as_of"]) if args.get("as_of") else qual.clock(session)
        data = analysis_svc.analyze(session, day, args.get("resources") or {}, args.get("goal") or "screen")
        fake = PlanAnalysis(as_of=day, goal=data["goal"], resources=data["resources"],
                            window_start=date.fromisoformat(data["window"]["start"]),
                            window_end=date.fromisoformat(data["window"]["end"]), snapshot=data, result=data["result"])
        return {"说明": "这是试算，不存档、不生效；要正式生效请到「方案分析」页分析", **analysis_text.payload(fake)}, None
    if name == "compare_analyses":
        a, b = session.get(PlanAnalysis, int(args["a_id"])), session.get(PlanAnalysis, int(args["b_id"]))
        if not a or not b:
            return {"error": "分析记录不存在"}, None
        return _diff_text(records.compare(a, b)), {"compare": [a.id, b.id]}
    if name == "list_pending_verifications":
        # 与行动清单、驾驶舱同一口径：已取消、已替换的不算；未完成 = 待办 + 逾期
        from ..services import work_items

        board = work_items.list_view(session)
        rows = [r for r in board["rows"] if r["status"] in ("todo", "overdue")]
        verify = [r for r in rows if r["kind"] == "verify"]
        return {
            "判定日": board["day"].isoformat(),
            "已反馈行动总数": board["counts"]["done"],
            "已反馈方案动作数": board["counts"]["by_kind"]["plan"]["done"],
            "已反馈核实任务数": board["counts"]["by_kind"]["verify"]["done"],
            "未完成行动总数": len(rows), "其中逾期": sum(1 for r in rows if r["status"] == "overdue"),
            "未完成方案动作数": len(rows) - len(verify), "未完成核实任务数": len(verify),
            "未指派负责人数": sum(1 for r in rows if not r["owner"]),
            "涉及客户数": len({r["customer_id"] for r in rows}),
            "明细": [{"customer_id": r["customer_id"], "来源": r["kind_text"], "要做什么": r["purpose"],
                    "问谁": r["ask_role"], "owner": r["owner"] or "未指派", "截止": str(r["due_date"] or ""),
                    "状态": r["status_text"]} for r in rows],
        }, None
    return {"error": f"未知工具 {name}"}, None


GROUNDING_FIX = (
    "系统自动核对发现，你的回答中以下内容在工具返回结果里找不到出处：{items}。\n"
    "常见原因是自己数了列表的个数或做了加减。请重写完整回答：这些数字或编号如果是你自己计算、计数、估计或举例的，删掉或改为引用工具结果中原有的数字；"
    "需要新数据就再调用工具。不要解释修改过程，直接给出新的完整回答。"
)


def _diff_text(d: dict) -> dict:
    line = lambda it: f"{it['action_id']} {it['action_name']}→{it['customer_id']}（{it['unit_cost_wan']}万）"  # noqa: E731
    return {
        "A": f"第 {d['a']['id']} 次 {d['a']['as_of']} {d['a']['goal_label']}（{d['a']['status_text']}）",
        "B": f"第 {d['b']['id']} 次 {d['b']['as_of']} {d['b']['goal_label']}（{d['b']['status_text']}）",
        "目标是否相同": d["same_goal"], "规则是否相同": d["same_rules"], "客群权重变化": d["weight_changes"] or "无",
        "B新加的": [line(x) for x in d["added"]] or ["无"], "B不再排的": [line(x) for x in d["removed"]] or ["无"],
        "两次都排的": [line(x) for x in d["kept"]] or ["无"],
        "花费(万) A → B": f"{d['totals']['a'].get('cost_wan', 0)} → {d['totals']['b'].get('cost_wan', 0)}",
        "客户数 A → B": f"{d['totals']['a'].get('customers', 0)} → {d['totals']['b'].get('customers', 0)}",
        "客户阶段变化": [f"{m['customer_id']}：{m['a_stage']} → {m['b_stage']}" for m in d["moved"]] or ["无"],
    }


def _fmt_ug(ug: dict) -> str:
    return "、".join(ug["numbers"] + ug["ids"])


def _rule_answer(session: Session, question: str, include_results: bool) -> Iterator[dict]:
    """模型不可用时展示可查证的数据，不推断交易结果或执行用户提出的试算。"""
    cid = re.search(r"C[0-9]{2,}", question.upper())
    if cid:
        name, args = "get_customer", {"customer_id": cid.group()}
    elif re.search("反馈|逾期|行动|待办|核实", question):
        name, args = "list_pending_verifications", {}
    else:
        name, args = "list_analyses", {}
    yield {"type": "tool_call", "name": name, "args": args}
    data, ui = run_tool(session, name, args)
    event = {"type": "tool_result", "name": name, "ui": ui, "ok": "error" not in data}
    if include_results:
        event["content"] = json.dumps(data, ensure_ascii=False, default=str)
    yield event
    if "error" in data:
        answer = data["error"]
    elif name == "get_customer":
        customer = data["客户分级"]
        answer = (f"{customer['customer_id']} {customer['name']} 当前处于{customer['stage']}。"
                  f"{customer['label']}。{customer['reason']}。请在「证据台账」核对原话。")
    elif name == "list_pending_verifications":
        answer = (f"截至 {data['判定日']}，已反馈 {data['已反馈行动总数']} 件"
                  f"（方案动作 {data['已反馈方案动作数']} 件、核实任务 {data['已反馈核实任务数']} 件），"
                  f"未反馈 {data['未完成行动总数']} 件（方案动作 {data['未完成方案动作数']} 件、"
                  f"核实任务 {data['未完成核实任务数']} 件），其中逾期 {data['其中逾期']} 件。"
                  "可在「行动清单」查看明细。")
    else:
        answer = f"生效方案已投入 {data['生效方案已投入(万)']} 万元。请在「方案分析」查看记录或用表单试算。"
    yield {"type": "answer", "source": "rule", "content": "AI 暂时不可用，以下是系统规则查询结果。\n\n" + answer}


def run_agent(
    session: Session, history: list[dict], question: str, include_results: bool = True
) -> Iterator[dict]:
    """逐步产出事件：tool_call / tool_result / answer / grounding / error。

    tool_result 事件带上工具返回给模型的内容（前端"查看引用数据"、评测都用它）。
    回答后自动做数字溯源检查：有找不到出处的数字/编号时，让模型修正一次；
    最后发出 grounding 事件，说明检查结果。
    """
    messages = [{"role": "system", "content": AGENT_SYSTEM}]
    for h in history[-10:]:
        if h.get("role") in ("user", "assistant") and h.get("content"):
            messages.append({"role": h["role"], "content": h["content"]})
    messages.append({"role": "user", "content": question})
    sources = [question]
    fixed_items: list[str] = []
    max_steps = get_config().llm.agent_max_steps
    for _ in range(max_steps + 1):
        try:
            msg = chat("agent", messages, tools=TOOLS)
        except LlmError:
            yield from _rule_answer(session, question, include_results)
            return
        calls = msg.tool_calls or []
        if not calls:
            answer = msg.content or ""
            ug = ungrounded(answer, "\n".join(sources))
            if (ug["numbers"] or ug["ids"]) and not fixed_items:
                fixed_items = ug["numbers"] + ug["ids"]
                yield {"type": "revising", "items": fixed_items}
                messages += [
                    {"role": "assistant", "content": answer},
                    {"role": "user", "content": GROUNDING_FIX.format(items=_fmt_ug(ug))},
                ]
                continue
            yield {"type": "answer", "content": answer}
            yield {
                "type": "grounding",
                "ok": not (ug["numbers"] or ug["ids"]),
                "numbers": ug["numbers"],
                "ids": ug["ids"],
                "revised": fixed_items,
            }
            return
        messages.append(
            {
                "role": "assistant",
                "content": msg.content or "",
                "tool_calls": [
                    {"id": c.id, "type": "function", "function": {"name": c.function.name, "arguments": c.function.arguments}}
                    for c in calls
                ],
            }
        )
        for c in calls:
            try:
                args = json.loads(c.function.arguments or "{}")
            except json.JSONDecodeError:
                args = {}
            yield {"type": "tool_call", "name": c.function.name, "args": args}
            try:
                result, ui = run_tool(session, c.function.name, args)
            except Exception as e:  # noqa: BLE001
                result, ui = {"error": str(e)}, None
            content = json.dumps(result, ensure_ascii=False, default=str)
            sources.append(content)
            ev = {"type": "tool_result", "name": c.function.name, "ui": ui, "ok": not (isinstance(result, dict) and "error" in result)}
            if include_results:
                ev["content"] = content
            yield ev
            messages.append({"role": "tool", "tool_call_id": c.id, "content": content})
    yield {"type": "answer", "content": "已达到工具调用步数上限，请把问题拆小一些再问。"}
