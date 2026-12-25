"""决策驾驶舱：各轮生效方案、执行结果、得分变化、下一步、阶段分布、客户得分折线。只读。"""

from __future__ import annotations

import json

from fastapi import APIRouter, Depends
from sqlmodel import Session

from ..ai.grounding import ungrounded
from ..ai.llm import LlmError, chat_text, is_configured
from ..ai.prompts import COCKPIT_SYSTEM
from ..db import get_session
from ..services import cockpit

router = APIRouter(prefix="/api/cockpit", tags=["决策驾驶舱"])


@router.get("")
def get_cockpit(session: Session = Depends(get_session)):
    return cockpit.build(session)


def advice(data: dict) -> dict:
    """AI 一句话建议：只用驾驶舱数据，数字和编号都要在数据里找得到，否则回退规则写的建议。"""
    rule = cockpit.rule_advice(data)
    if not is_configured("explain"):
        return {"text": rule, "source": "rule", "checks": []}
    src = json.dumps(cockpit.advice_source(data), ensure_ascii=False)
    try:
        text = chat_text("explain", COCKPIT_SYSTEM, src)
    except LlmError:
        return {"text": rule, "source": "rule", "checks": ["AI 暂时不可用，以下是规则建议"]}
    ug = ungrounded(text, src)
    if ug["numbers"] or ug["ids"]:
        return {"text": rule, "source": "rule",
                "checks": [f"AI 写了数据里没有的数字或编号：{'、'.join(ug['numbers'] + ug['ids'])}，改用规则建议"]}
    return {"text": text.strip(), "source": "ai", "checks": []}


@router.get("/advice")
def get_advice(session: Session = Depends(get_session)):
    return advice(cockpit.build(session))
