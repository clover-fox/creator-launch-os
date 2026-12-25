"""场景、求解、对比、手工方案校验、AI 解读、第 30 天复盘、AI 助手。"""

from __future__ import annotations

import json
import logging
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from sqlmodel import Session, select

from ..ai.agent import baseline, run_agent
from ..ai.llm import LlmError, is_configured
from ..config import get_config, get_profile
from ..db import get_engine, get_session
from ..models import LlmCallLog, Review, Scenario
from ..services.planning import build_input, describe_overrides, solve_scenario
from ..services.review import later_diff
from ..solver.engine import compare, compute_usage

router = APIRouter(prefix="/api", tags=["旧的场景与复盘（只读留档）"])
RETIRED = "试算场景已停用：请在「方案分析」里分析（AI 助手可以试算，不存档、不生效）；旧场景只读留档"


def _retired():
    raise HTTPException(410, RETIRED)


def _sse(make_events) -> StreamingResponse:
    """make_events(session) 返回事件迭代器；流式响应在请求处理结束后才执行，因此自建会话。"""

    def gen():
        try:
            with Session(get_engine()) as session:
                for ev in make_events(session):
                    yield f"data: {json.dumps(ev, ensure_ascii=False, default=str)}\n\n"
        except LlmError:
            yield f"data: {json.dumps({'type': 'error', 'content': 'AI 暂时不可用，请稍后再试'}, ensure_ascii=False)}\n\n"
        except Exception:  # noqa: BLE001
            logging.getLogger(__name__).exception("助手查询失败")
            yield f"data: {json.dumps({'type': 'error', 'content': '暂时无法查询，请稍后再试'}, ensure_ascii=False)}\n\n"
        yield "data: {\"type\": \"done\"}\n\n"

    return StreamingResponse(gen(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"})


def _scenario_out(sc: Scenario) -> dict:
    d = sc.model_dump(mode="json")
    d["changes"] = describe_overrides(sc.overrides or {})
    return d


# ---------- 场景 ----------


@router.get("/scenarios")
def list_scenarios(session: Session = Depends(get_session)):
    baseline(session)
    return [_scenario_out(s) for s in session.exec(select(Scenario).order_by(Scenario.id)).all()]


class ScenarioIn(BaseModel):
    name: str
    description: str = ""
    base_scenario_id: Optional[int] = None
    overrides: dict = {}


@router.post("/scenarios")
def create_scenario(data: ScenarioIn, session: Session = Depends(get_session)):
    _retired()


@router.get("/scenarios/{sc_id}")
def get_scenario(sc_id: int, session: Session = Depends(get_session)):
    sc = session.get(Scenario, sc_id)
    if not sc:
        raise HTTPException(404, "场景不存在")
    if sc.result is None:
        solve_scenario(session, sc)
    return _scenario_out(sc)


@router.put("/scenarios/{sc_id}")
def update_scenario(sc_id: int, data: ScenarioIn, session: Session = Depends(get_session)):
    _retired()


@router.delete("/scenarios/{sc_id}")
def delete_scenario(sc_id: int, session: Session = Depends(get_session)):
    _retired()


@router.post("/scenarios/{sc_id}/solve")
def solve(sc_id: int, session: Session = Depends(get_session)):
    sc = session.get(Scenario, sc_id)
    if not sc:
        raise HTTPException(404, "场景不存在")
    return _scenario_out(solve_scenario(session, sc))


@router.get("/compare")
def compare_scenarios(a: int, b: int, session: Session = Depends(get_session)):
    sa, sb = session.get(Scenario, a), session.get(Scenario, b)
    if not sa or not sb:
        raise HTTPException(404, "场景不存在")
    for s in (sa, sb):
        if s.result is None:
            solve_scenario(session, s)
    return {"a": _scenario_out(sa), "b": _scenario_out(sb), "diff": compare(sa.result, sb.result)}


class ForceIn(BaseModel):
    action_id: str
    customer_id: Optional[str] = None
    period: Optional[str] = "FIRST"
    save: bool = False


@router.post("/scenarios/{sc_id}/force")
def force_keep(sc_id: int, data: ForceIn, session: Session = Depends(get_session)):
    _retired()


class ValidateIn(BaseModel):
    overrides: dict = {}
    items: list[dict]


@router.post("/plans/validate")
def validate_plan(data: ValidateIn, session: Session = Depends(get_session)):
    """手工调整方案时实时校验四道资源上限与单项次数上限。"""
    inp = build_input(session, data.overrides)
    known = {a.id for a in inp.actions}
    bad = [it for it in data.items if it.get("action_id") not in known or it.get("period") not in ("FIRST", "LATER")]
    if bad:
        raise HTTPException(400, f"方案明细有误：{bad[:3]}")
    return compute_usage(inp, data.items)


@router.post("/scenarios/{sc_id}/explain")
def explain(sc_id: int, session: Session = Depends(get_session)):
    _retired()


@router.post("/compare/explain")
def explain_compare(a: int, b: int, session: Session = Depends(get_session)):
    _retired()


# ---------- 复盘 ----------


class ReviewIn(BaseModel):
    base_scenario_id: int
    name: str = "第 30 天复盘"


def _review_out(session: Session, rv: Review) -> dict:
    d = rv.model_dump(mode="json")
    d["later_diff"] = later_diff(session, rv)
    nxt = session.get(Scenario, rv.next_scenario_id)
    d["next_scenario"] = _scenario_out(nxt) if nxt else None
    return d


@router.get("/reviews")
def list_reviews(session: Session = Depends(get_session)):
    return [_review_out(session, r) for r in session.exec(select(Review).order_by(Review.id.desc())).all()]


@router.post("/reviews")
def create_review(data: ReviewIn, session: Session = Depends(get_session)):
    """第 30 天复盘已并入「方案分析」：在第 30 天做一次分析即是复盘。旧复盘记录只读留档。"""
    raise HTTPException(410, "第 30 天复盘已并入「方案分析」：在复盘日做一次分析，页面会给出复盘判定和与上一次生效方案的对比")


@router.post("/reviews/{rv_id}/report")
def review_report(rv_id: int, session: Session = Depends(get_session)):
    raise HTTPException(410, "第 30 天复盘已并入「方案分析」")


# ---------- AI 助手 ----------


class ChatIn(BaseModel):
    question: str
    history: list[dict] = []


@router.post("/assistant/chat")
def assistant_chat(data: ChatIn):
    return _sse(lambda s: run_agent(s, data.history, data.question))


# ---------- 系统状态 ----------


@router.get("/status")
def status(session: Session = Depends(get_session)):
    from ..services import qualification as qual

    cfg = get_config()
    p = cfg.llm.providers[cfg.llm.default_provider]
    return {
        "profile": get_profile(),
        "llm_configured": is_configured(),
        "provider": cfg.llm.default_provider,
        "model": p.model,
        "decision_date": qual.clock(session).isoformat(),
        "cap_scope": cfg.solver.action_cap_scope,
    }


@router.get("/llm-logs")
def llm_logs(limit: int = 50, session: Session = Depends(get_session)):
    return session.exec(select(LlmCallLog).order_by(LlmCallLog.id.desc()).limit(limit)).all()
