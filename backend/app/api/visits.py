"""客户明细：一行一次拜访。保存后后台抽取证据，按行作废、重抽，删除留档。"""

from __future__ import annotations

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from sqlmodel import Session

from ..db import get_session
from ..services import manual
from ..services import visits as svc

router = APIRouter(prefix="/api/data", tags=["客户明细"])


def schedule(request: Request, background: BackgroundTasks, jobs: list[tuple[int, int]]) -> None:
    if jobs:
        background.add_task(svc.run_jobs, request.app.state.write_lock, jobs)


def _invalidate(session: Session) -> None:
    from .master import _invalidate_scenarios

    _invalidate_scenarios(session)


@router.get("/visits")
def list_visits(session: Session = Depends(get_session)):
    """客户明细的全部行（同一客户可以有多行），附每行抽出的证据。"""
    return svc.list_rows(session)


@router.post("/visits")
def create_visit(data: dict, request: Request, background: BackgroundTasks, session: Session = Depends(get_session)):
    try:
        visit, jobs = svc.create_visit(session, data)
    except (svc.VisitError, ValueError) as e:
        session.rollback()
        raise HTTPException(400, str(e)) from e
    svc.regrade(session, "新增拜访")
    _invalidate(session)
    session.commit()
    schedule(request, background, jobs)
    return {"visit_id": visit.id, "customer_id": visit.customer_id, "extracting": bool(jobs)}


@router.put("/visits/{visit_id}")
def update_visit(visit_id: int, data: dict, request: Request, background: BackgroundTasks,
                 session: Session = Depends(get_session)):
    try:
        jobs = svc.update_visit(session, visit_id, data)
    except LookupError as e:
        raise HTTPException(404, str(e)) from e
    except (svc.VisitError, ValueError) as e:
        session.rollback()
        raise HTTPException(400, str(e)) from e
    _invalidate(session)
    session.commit()
    schedule(request, background, jobs)
    return {"visit_id": visit_id, "extracting": bool(jobs)}


@router.post("/visits/{visit_id}/extract")
def retry_visit(visit_id: int, request: Request, background: BackgroundTasks, session: Session = Depends(get_session)):
    """补抽：AI 没连上或抽取失败的行，再抽一次。"""
    try:
        jobs = svc.retry_visit(session, visit_id)
    except LookupError as e:
        raise HTTPException(404, str(e)) from e
    session.commit()
    schedule(request, background, jobs)
    return {"visit_id": visit_id, "extracting": bool(jobs)}


@router.get("/visits/{visit_id}/manual")
def manual_editor(visit_id: int, session: Session = Depends(get_session)):
    try:
        return manual.editor(session, visit_id)
    except LookupError as e:
        raise HTTPException(404, str(e)) from e


@router.put("/visits/{visit_id}/manual")
def save_manual(visit_id: int, data: manual.Revision, session: Session = Depends(get_session)):
    try:
        result = manual.save(session, visit_id, data)
    except LookupError as e:
        raise HTTPException(404, str(e)) from e
    except manual.Conflict as e:
        raise HTTPException(409, str(e)) from e
    except ValueError as e:
        session.rollback()
        raise HTTPException(400, str(e)) from e
    _invalidate(session)
    session.commit()
    return result


@router.delete("/visits/{visit_id}")
def delete_visit(visit_id: int, session: Session = Depends(get_session)):
    try:
        out = svc.delete_visit(session, visit_id)
    except LookupError as e:
        raise HTTPException(404, str(e)) from e
    except svc.VisitError as e:
        session.rollback()
        raise HTTPException(400, str(e)) from e
    _invalidate(session)
    session.commit()
    return out


@router.delete("/customers/{customer_id}")
def delete_customer(customer_id: str, session: Session = Depends(get_session)):
    """删除客户：全部证据作废留档，核实任务关闭留档。"""
    try:
        out = svc.delete_customer(session, customer_id)
    except LookupError as e:
        raise HTTPException(404, str(e)) from e
    _invalidate(session)
    session.commit()
    return out


@router.get("/segments/{segment_id}/impact")
def segment_impact(segment_id: str, session: Session = Depends(get_session)):
    """改这条客户信号会让多少家客户重新抽取。"""
    return svc.segment_impact(session, segment_id)
