"""行动清单：方案动作 + 核实任务。在行动上反馈 = 新增一条拜访并关联这条行动，保存后后台抽取。"""

from __future__ import annotations

from datetime import date

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlmodel import Session, select

from ..models import SimBatch
from ..services import sim_feedback as sim

from ..db import get_session
from ..services import visits as visit_svc
from ..services import work_items as svc
from .visits import _invalidate, schedule

router = APIRouter(prefix="/api/work-items", tags=["行动清单"])


@router.get("")
def list_items(on: date | None = None, session: Session = Depends(get_session)):
    """全部行动及其状态（按日期 on 算，默认取时钟、最近拜访日和最近生效分析日中的最晚一天），附反馈拜访和抽取进度。只读。"""
    return svc.list_view(session, on)


@router.post("/{item_id}/feedback")
def feedback(item_id: int, data: dict, request: Request, background: BackgroundTasks,
             session: Session = Depends(get_session)):
    """反馈：新增一条拜访并关联行动，先返回「已反馈 · 抽取中」，后台抽取；抽取失败仍算反馈，可补抽或手动抽取。"""
    try:
        visit, jobs, created = svc.add_feedback(session, item_id, data)
    except LookupError as e:
        raise HTTPException(404, str(e)) from e
    except (svc.FeedbackError, visit_svc.VisitError, ValueError) as e:
        session.rollback()
        raise HTTPException(400, str(e)) from e
    if created:
        visit_svc.regrade(session, "行动反馈")
        _invalidate(session)
    session.commit()
    schedule(request, background, jobs)
    return {"visit_id": visit.id, "work_item_id": item_id, "created": created, "extracting": bool(jobs),
            "status_text": "已反馈 · 抽取中" if jobs else "已反馈"}


# ---------- 模拟反馈（演示用） ----------


class SimIn(BaseModel):
    item_ids: list[int] = []
    analysis_id: int | None = None


class CleanupIn(BaseModel):
    batch_id: int | None = None
    preview: bool = True


@router.post("/simulate")
def simulate(data: SimIn, request: Request, background: BackgroundTasks, session: Session = Depends(get_session)):
    """逐条（item_ids）或按方案（analysis_id）生成模拟反馈：先登记批次并返回，后台生成、写入、抽取。"""
    try:
        batch, schedule_generation = sim.start(session, data.item_ids, data.analysis_id)
    except LookupError as e:
        raise HTTPException(404, str(e)) from e
    except sim.SimError as e:
        raise HTTPException(400, str(e)) from e
    if schedule_generation:
        background.add_task(sim.run, request.app.state.write_lock, batch.id)
    return sim.progress(session, batch)


@router.get("/simulate")
def batches(session: Session = Depends(get_session)):
    rows = session.exec(select(SimBatch).order_by(SimBatch.id.desc())).all()
    return [sim.progress(session, b) for b in rows[:20]]


@router.get("/simulate/{batch_id}")
def batch(batch_id: int, session: Session = Depends(get_session)):
    b = session.get(SimBatch, batch_id)
    if b is None:
        raise HTTPException(404, "批次不存在（可能已重置）")
    return sim.progress(session, b)


@router.post("/simulate/cleanup")
def cleanup(data: CleanupIn, session: Session = Depends(get_session)):
    """先预览（preview=true）再清理：按批次或全部撤回模拟反馈。"""
    out = sim.cleanup(session, data.batch_id, preview=data.preview)
    if not data.preview:
        _invalidate(session)
        session.commit()
    return out
