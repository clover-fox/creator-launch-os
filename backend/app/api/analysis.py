"""方案分析：输入 → 方案 → 说明 → 与上一次对比 → 生效（下发到行动清单）；历史记录、重放、对比、额度提醒。"""

from __future__ import annotations

from datetime import date
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlmodel import Session, select

from ..ai import analysis_text, plan_ai
from ..db import get_session
from ..models import PlanAnalysis
from ..services import analysis as svc
from ..services import qualification as qual
from ..services import records
from ..services import work_items

router = APIRouter(prefix="/api/analyses", tags=["方案分析"])


def _get(session: Session, aid: int) -> PlanAnalysis:
    row = session.get(PlanAnalysis, aid)
    if row is None:
        raise HTTPException(404, "分析记录不存在")
    return row


def detail(session: Session, row: PlanAnalysis) -> dict:
    out = row.model_dump(mode="json")
    out["goal_label"] = svc.GOALS.get(row.goal, row.goal)
    out["items"] = svc.items_with_info(row.result, row.snapshot)
    out["status_text"] = records.STATUS_TEXT.get(row.status, row.status)
    prev = session.get(PlanAnalysis, row.previous_id) if row.previous_id else None
    out["previous"] = records.compare(prev, row) if prev else None
    out["quota"] = svc.quota(session, row)
    out["work_items"] = work_items.analysis_summary(session, row)
    return out


@router.get("/defaults")
def defaults(session: Session = Depends(get_session)):
    cfg = qual.rules()
    return {"feedback_limit": work_items.feedback_limit(session),
            "resources": svc.default_resources(session), "today": qual.business_today().isoformat(),
            "replay_date": cfg.setting("replay_date"), "suggested_date": svc.suggested_date(session).isoformat(),
            "goals": svc.GOALS, "labels": svc.RESOURCE_LABELS}


@router.get("/recommend")
def recommend(as_of: date, ai: bool = False, session: Session = Depends(get_session)):
    """各目标可投客户数和建议目标；ai=true 时再附一两句 AI 说明（不通过数字核对就用规则说明）。目标由人来选。"""
    try:
        out = svc.recommend(session, as_of)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    if ai:
        text = analysis_text.recommend(out)
        out["ai_text"], out["ai_source"] = text["text"], text["source"]
    return out


@router.get("/spend")
def spend(session: Session = Depends(get_session)):
    """资源账：每份生效方案投了哪些动作、花多少（生成即计入投入；已替换的不计）。"""
    rows = qual.effective_spend(session)
    by = {}
    for x in rows:
        g = by.setdefault(x["analysis_id"], {"analysis_id": x["analysis_id"], "as_of": x["as_of"],
                                             "window_start": x["window_start"], "window_end": x["window_end"],
                                             "items": [], "cost_wan": 0.0, "person_days": 0.0})
        g["items"].append({"action_id": x["action_id"], "customer_id": x["customer_id"], "cost_wan": x["cost_wan"],
                           "person_days": x["person_days"]})
        g["cost_wan"] = round(g["cost_wan"] + x["cost_wan"], 2)
        g["person_days"] = round(g["person_days"] + x["person_days"], 2)
    return {"plans": list(by.values()), "cost_wan": round(sum(x["cost_wan"] for x in rows), 2),
            "person_days": round(sum(x["person_days"] for x in rows), 2)}


@router.get("")
def list_analyses(session: Session = Depends(get_session)):
    return [records.summary(r) for r in session.exec(select(PlanAnalysis).order_by(PlanAnalysis.id.desc())).all()]


class AnalysisIn(BaseModel):
    as_of: date
    goal: str
    resources: dict = {}
    weights_override: dict = {}  # 一句话调方案试算后点「按调整生成」：本次局部覆盖的客群权重
    confirm_replace: bool = False  # 同一天已有生效方案（还没反馈）：用户确认后才替换


@router.post("")
def create(data: AnalysisIn, session: Session = Depends(get_session)):
    try:
        row = records.create(session, data.as_of, data.resources, data.goal, data.weights_override,
                             data.confirm_replace)
    except records.ReplaceError as e:
        session.rollback()
        raise HTTPException(409, {"code": e.code, "message": e.message, "plans": e.plans}) from e
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    return detail(session, row)


@router.get("/compare")
def compare(a: int, b: int, session: Session = Depends(get_session)):
    return records.compare(_get(session, a), _get(session, b))


@router.get("/{aid}")
def get_one(aid: int, session: Session = Depends(get_session)):
    return detail(session, _get(session, aid))


@router.post("/{aid}/explain")
def explain(aid: int, session: Session = Depends(get_session)):
    """生成说明（只用快照数据）。已有说明的记录不再改写。"""
    row = _get(session, aid)
    if not row.explanation:
        out = analysis_text.explain(row)
        row.explanation, row.explanation_source = out["text"], out["source"]
        row.explanation_model, row.explanation_checks = out["model"], out["checks"]
        session.add(row)
        session.commit()
        session.refresh(row)
    return detail(session, row)


@router.post("/{aid}/replay")
def replay(aid: int, session: Session = Depends(get_session)):
    return records.replay(_get(session, aid))


# ---------- AI 三项（只读：不写库、不派行动；模型不可用时退回规则结果） ----------


@router.get("/{aid}/ai-review")
def ai_review(aid: int, ai: bool = True, session: Session = Depends(get_session)):
    """审方案：基于冻结快照标风险（证据过旧、单一联系人、原话与打分不符、前置未满足），只标不改。"""
    return plan_ai.review_plan(session, _get(session, aid), use_ai=ai)


@router.get("/{aid}/review-quotes")
def review_quotes(aid: int, ai: bool = True, session: Session = Depends(get_session)):
    """复盘对照原话：上一轮每条行动、截面内的反馈原话、规则算的进展；AI 只加一句对照说明。"""
    return plan_ai.review_quotes(session, _get(session, aid), use_ai=ai)


class AdjustIn(BaseModel):
    text: str = ""
    goal: Optional[str] = None
    weights: dict = {}
    resources: dict = {}


@router.post("/{aid}/adjust")
def adjust(aid: int, data: AdjustIn, session: Session = Depends(get_session)):
    """一句话调方案（或参数表单）：只支持目标、客群权重（本次局部）、资源上限（只降不升）；并排试算，零派发。"""
    if len(data.text) > 300:
        raise HTTPException(400, "一句话不要超过 300 字")
    return plan_ai.adjust(session, _get(session, aid), data.text, data.goal, data.weights, data.resources)
