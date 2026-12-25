"""纪要原文、核实任务。"""

from __future__ import annotations

from datetime import date
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlmodel import Session, select

from ..db import get_session
from ..models import RawNote, Scenario, TaskStatus, VerificationTask, WorkItem
from ..services import qualification as qual
from ..services import work_items

router = APIRouter(prefix="/api", tags=["证据与机会"])


def _invalidate(session: Session) -> None:
    for sc in session.exec(select(Scenario)).all():
        if sc.result is not None:
            sc.result = None
            sc.explanation = ""
            session.add(sc)


# ---------- 纪要原文 ----------
# 新纪要在客户明细里记（/api/data/visits，一行一次拜访），保存后自动抽取；单条撤回在 /api/qualification 下进行。


@router.get("/raw-notes/{note_id}")
def get_raw_note(note_id: int, session: Session = Depends(get_session)):
    note = session.get(RawNote, note_id)
    if not note:
        raise HTTPException(404, "原文不存在")
    return note


# ---------- 核实任务 ----------


@router.get("/tasks")
def list_tasks(session: Session = Depends(get_session)):
    tasks = session.exec(select(VerificationTask).order_by(VerificationTask.status, VerificationTask.customer_id)).all()
    facts = qual.rules().facts
    return [
        {**row.model_dump(mode="json"), "question": facts[row.question].get("question") or f"核实{facts[row.question]['name']}"}
        if row.origin == "qualification" and row.question in facts else row
        for row in tasks
    ]


class TaskIn(BaseModel):
    customer_id: str
    evidence_id: Optional[int] = None
    question: str
    ask_role: str = ""
    owner: str = ""
    due_date: Optional[date] = None
    status: TaskStatus = TaskStatus.TODO
    result: str = ""


@router.post("/tasks")
def create_task(data: TaskIn, session: Session = Depends(get_session)):
    t = VerificationTask(**data.model_dump(), origin="manual")
    session.add(t)
    session.flush()
    work_items.sync_verify(session, t, qual.clock(session))  # 手工加的问题也进行动清单
    session.commit()
    session.refresh(t)
    return t


def _fed_back(session: Session, task_id: int) -> bool:
    return any(work_items.has_feedback(session, w.id) for w in session.exec(
        select(WorkItem).where(WorkItem.task_id == task_id)).all())


@router.put("/tasks/{task_id}")
def update_task(task_id: int, data: dict, session: Session = Depends(get_session)):
    """只改问法、问谁、负责人、期限、结果。客户不能改（行动和反馈已绑定客户）；规则派的任务状态由规则同步，
    手工任务只能取消或重开。完成看行动反馈，不在这里登记。"""
    t = session.get(VerificationTask, task_id)
    if not t:
        raise HTTPException(404, "任务不存在")
    if "customer_id" in data and data["customer_id"] != t.customer_id:
        raise HTTPException(400, "核实任务的客户不能改；问错了客户请取消后另加一条")
    if "status" in data and data["status"] != t.status:
        if t.origin == "qualification":
            raise HTTPException(400, "规则派的核实任务由规则同步状态；完成以行动清单上的反馈为准")
        if data["status"] not in (TaskStatus.CANCELLED, TaskStatus.TODO):
            raise HTTPException(400, "手工任务只能取消或重开；完成以行动清单上的反馈为准")
        t.status = TaskStatus(data["status"])
    for k in ("question", "ask_role", "owner", "result"):
        if k in data:
            setattr(t, k, data[k])
    if "due_date" in data:
        t.due_date = date.fromisoformat(data["due_date"]) if data["due_date"] else None
    VerificationTask.model_validate(t.model_dump())
    session.add(t)
    session.flush()
    work_items.sync_verify(session, t, qual.clock(session))
    session.commit()
    session.refresh(t)
    return t


@router.delete("/tasks/{task_id}")
def delete_task(task_id: int, session: Session = Depends(get_session)):
    """只能删还没有反馈的手工任务；规则派的、已有反馈的只能留档。"""
    t = session.get(VerificationTask, task_id)
    if not t:
        raise HTTPException(404, "任务不存在")
    if t.origin == "qualification":
        raise HTTPException(400, "规则派的核实任务不能删除，问题解决后规则会自动关闭")
    if _fed_back(session, task_id):
        raise HTTPException(400, "这条任务已有反馈，不能删除，可以取消")
    for w in session.exec(select(WorkItem).where(WorkItem.task_id == task_id)).all():
        session.delete(w)
    session.delete(t)
    session.commit()
    return {"ok": True}
