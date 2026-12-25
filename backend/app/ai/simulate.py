"""演示用 AI 模拟反馈：为行动清单上的行动生成一条「业务员反馈」原话，走与真实反馈同一写入路径（services/sim_feedback.py）。

- 方案动作：写这个动作的执行情况。结果整体偏正向（约七成升级、两成不变、一成未答），按客户得分分配；
  升级的写清完成词和下一步（对接人、日期），抽取和规则校验能识别。
- 核实任务：按问题写客户的答复，不套 R 动作模板。
- 每条都给出同一客户截至模拟日的历史原话，模型据此写得前后一致；日期由系统定，限制在行动时间窗内。
- 模型没连上、超时或输出不合格时按规则模板生成，并标来源（template）。
"""

from __future__ import annotations

import json
from typing import Literal

from pydantic import BaseModel

from ..rules.qualification import Engine
from ..services import qualification as qual
from .llm import LlmError, chat_json, is_configured

OUTCOMES = ("up", "same", "none")  # 升级 / 不变 / 未答
# 各客群客户原话里的说话人（职务要在 rules.yaml 的职务词表里，抽取才认）
ROLE = {"E01": "品类采购经理", "E02": "门店负责人", "E03": "总部对接人"}
STORE_ROLE = "店长"
# 做完这一步之后的下一步（第一步动作接第二步；第二步动作之后谈采购预算）
NEXT = {"R1": "R2", "R3": "R4", "R5": "R6"}


class SimRow(BaseModel):
    item_id: int
    outcome: Literal["up", "same", "none"]
    known_signal: str
    status: str
    pending_item: str


class SimOut(BaseModel):
    rows: list[SimRow]


def _short(cfg, aid: str) -> str:
    return (cfg.actions[aid].short or cfg.actions[aid].name) if aid in cfg.actions else aid


def role_of(cfg, cid: str, segment: str) -> str:
    return STORE_ROLE if cid in Engine(cfg).member_of else ROLE.get(segment, "门店负责人")


def plan_outcomes(specs: list[dict]) -> dict[int, str]:
    """规则模板的结果分配：方案动作按客户得分从高到低，约七成升级、两成不变、其余未答；核实任务记为不变。"""
    plans = sorted((s for s in specs if s["kind"] == "plan"), key=lambda s: (-s.get("score", 0), s["customer_id"]))
    n = len(plans)
    up = max(1, round(n * 0.7)) if n else 0
    same = round(n * 0.2)
    out = {s["item_id"]: "same" for s in specs}
    for i, s in enumerate(plans):
        out[s["item_id"]] = "up" if i < up else "same" if i < up + same else "none"
    return out


def _question(text: str) -> str:
    return text.split("（")[0].strip("？?。 ")


def template_row(cfg, spec: dict, outcome: str) -> dict:
    role = role_of(cfg, spec["customer_id"], spec["segment_id"])
    if spec["kind"] == "verify":
        q = _question(spec["question"])
        signal = f"{role}答复：{q}这件事还在内部确认，月底前给准信"
        return {"item_id": spec["item_id"], "outcome": "same", "known_signal": signal,
                "status": f"已问{q}，待答复", "pending_item": q}
    aid = spec["action_id"]
    short = _short(cfg, aid)
    follow = spec["follow_date"]
    nxt = NEXT.get(aid)
    if outcome == "up" and nxt:
        n_short = _short(cfg, nxt)
        # 下一步承诺 M2 的四个要素写全、主语明确：说话人（职务）+ 确认同意 + 动作 + 对接人 + 唯一日期
        signal = f"{role}说{short}已举办，试听体验环节要用；{role}确认同意下一步做{n_short}，由{role}对接，{n_short}定于{follow}"
        status, pending = f"{short}已完成，下一步{n_short}定于{follow}", f"确认{n_short}人选、场地和时长"
    elif outcome == "up":
        signal = f"{role}说{short}已完成，试听体验环节效果好；拟申报预算，项目为试听体验系统，周期为2027年"
        status, pending = f"{short}已完成，客户拟申报 2027 年预算", "确认预算申报进度和采购流程"
    elif outcome == "same":
        signal = f"{role}说{short}改期了，还没举办，下月再定时间"
        status, pending = f"{short}改期，还没举办", f"确认{short}新日期"
    else:
        signal = f"约定的{short}客户没来，电话暂无回应"
        status, pending = f"{short}没做成，客户暂无回应", "换人或换渠道再联系"
    return {"item_id": spec["item_id"], "outcome": outcome, "known_signal": signal, "status": status, "pending_item": pending}


SYSTEM = """你在为一个消费电子渠道销售决策系统生成演示用的「行动反馈」：业务员做完一条行动后，记下的客户原话。
给定若干条行动（方案动作或核实任务），每条写一条反馈。要求：
- 每条行动恰好一条，item_id 与给定一致。
- 方案动作：结果整体偏正向（约七成 up、两成 same、一成 none）；参考客户历史原话，写得前后一致。
  有人答复时 known_signal 开头写给定的说话人职务。客户没来或未答时不要虚构说话人。
  up：必须含「{动作简称}已举办」或「{动作简称}已完成」，并写出客户点到的具体环节（如试听体验），再写清下一步：
      有下一步动作的，逐字复制对应行动的「升级时必写原句」，单独成句
      （这一句里只出现这一个日期）；没有下一步动作的，写出具体预算项目，例如「拟申报预算，项目为试听体验系统，周期为2027年」。禁止省略号或占位符。
  same：写动作改期、还没举办，不写完成词。
  none：写客户没来、暂无回应，或「不安排{动作简称}了」。
- 核实任务：按「要问清楚什么」写客户的答复原话（开头写说话人职务），可以答清，也可以说还在确认；outcome 答清写 up，没答清写 same。
- status（当前状态）、pending_item（待核事项）用中文写出结果和下一步要核实的事。
- 只输出 JSON，每条必须包含以下全部五个字段，不能改名或省略：
{"rows":[{"item_id":1,"outcome":"up","known_signal":"客户原话","status":"当前状态","pending_item":"待核事项"}]}。"""


def ai_rows(cfg, specs: list[dict]) -> list[dict] | None:
    if not specs or not is_configured("explain"):
        return None
    data = [{"item_id": s["item_id"], "类型": "方案动作" if s["kind"] == "plan" else "核实任务",
             "客户": s["customer_name"], "说话人职务": role_of(cfg, s["customer_id"], s["segment_id"]),
             **({"动作简称": _short(cfg, s["action_id"]),
                 "下一步简称": _short(cfg, NEXT[s["action_id"]]) if s["action_id"] in NEXT else "无",
                 "下一步日期": s["follow_date"], "客户得分": s.get("score", 0)} if s["kind"] == "plan"
                else {"要问清楚什么": s["question"]}),
             "客户历史原话": s["history"][-5:]} for s in specs]
    for item, spec in zip(data, specs):
        if spec["kind"] == "plan" and spec["action_id"] in NEXT:
            role, action = item["说话人职务"], item["下一步简称"]
            item["升级时必写原句"] = f"{role}确认同意下一步做{action}，由{role}对接，{action}定于{spec['follow_date']}"
    completed = cfg.validation.get("completed_terms", [])
    want = {s["item_id"]: s for s in specs}

    def check(obj: SimOut) -> list[str]:
        errors = []
        if {r.item_id for r in obj.rows} != set(want) or len(obj.rows) != len(want):
            errors.append("每条行动恰好一条，item_id 要与给定一致")
        for r in obj.rows:
            s = want.get(r.item_id)
            if s is None:
                continue
            if r.status.strip() in ("", *OUTCOMES) or r.pending_item.strip() in ("", *OUTCOMES):
                errors.append(f"{r.item_id} 的 status、pending_item 要写中文，不要写 up/same/none")
            if any(mark in r.known_signal for mark in ("…", "...", "{", "}", "某某", "XXX")):
                errors.append(f"{r.item_id} 的原话含占位符，请写出具体项目和执行情况")
            role = role_of(cfg, s["customer_id"], s["segment_id"])
            if r.outcome == "none" and s["kind"] == "plan":
                if not any(term in r.known_signal for term in ("没来", "未到", "未出席", "未答", "未联系上", "未回复", "暂无回应", "不安排")):
                    errors.append(f"{r.item_id} 未答要写清客户没来、暂无回应或不安排")
                continue
            if role not in r.known_signal:
                errors.append(f"{r.item_id} 的原话要写出说话人职务「{role}」")
            if s["kind"] != "plan":
                continue
            short = _short(cfg, s["action_id"])
            if r.outcome == "up" and not any(short + t in r.known_signal for t in completed):
                errors.append(f"{r.item_id} 是 up，原话要写「{short}已举办」或「{short}已完成」")
            if r.outcome == "up" and s["action_id"] in NEXT:
                n_short = _short(cfg, NEXT[s["action_id"]])
                need = f"{role}确认同意下一步做{n_short}"
                if need not in r.known_signal or f"由{role}对接" not in r.known_signal or s["follow_date"] not in r.known_signal:
                    errors.append(f"{r.item_id} 是 up，要写「{need}，由{role}对接，{n_short}定于{s['follow_date']}」")
        return errors

    try:
        out, _ = chat_json("explain", SYSTEM, json.dumps(data, ensure_ascii=False), SimOut, check)
    except LlmError:
        return None
    except Exception:  # noqa: BLE001  断网、超时等：退回模板，不阻塞
        return None
    return [r.model_dump() for r in out.rows]


def generate(specs: list[dict]) -> tuple[list[dict], str]:
    """返回 (每条行动的反馈, 生成方式 ai / template)。不读写库。"""
    cfg = qual.rules()
    rows = ai_rows(cfg, specs)
    if rows is not None:
        return rows, "ai"
    outcomes = plan_outcomes(specs)
    return [template_row(cfg, s, outcomes[s["item_id"]]) for s in specs], "template"
