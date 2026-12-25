"""客户分级、核实触达、回放时钟与证据历史。"""

from datetime import date
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlmodel import Session, select

from ..db import get_session
from ..models import ContactLog, Customer, CustomerVisit, LedgerEntry, LedgerState, PhaseLimit, QualEvidence, QualEvidenceStatus, QualRun, Setting, VerificationTask
from ..rules.qualification import capacity
from ..services import qualification as svc
from ..services import weights as seg_weights

router = APIRouter(prefix="/api/qualification", tags=["客户分级"])


@router.get("")
def qualifications(session: Session = Depends(get_session)):
    """只读：判定结果按当前证据和时钟现算，不写库。释放、落档和任务同步由“推进时钟”完成。"""
    a = svc.assess(session)
    svc.attach_tasks(session, a)
    items = svc.snapshot(a)
    table = seg_weights.weights(session)
    for item in items.values():  # 排方案用的客户得分：原始分（八个维度相加）× 客群权重；分级判定本身不乘权重
        w = seg_weights.weight_of(table, item["segment_id"])
        item.update(raw_score=item["rank"], weight=w, score=seg_weights.apply(item["rank"], w))
    return {"as_of": a.ctx.as_of, "rules_version": a.eng.cfg.version, "customers": list(items.values()),
            "cohorts": a.cohorts, "review_day": svc.review_day(session), "dashboard": svc.dashboard(session, a),
            "stages": [{"id": x["id"], "name": x["name"]} for x in a.eng.cfg.stages],
            "stage_steps": svc.stage_steps(a.eng.cfg),
            "pending_tick": svc.needs_tick(session), "segment_weights": table}


@router.post("/tick")
def tick(session: Session = Depends(get_session)):
    """推进时钟：释放到期预留、无回应落档、同步核实任务。真实时钟模式下后台每个业务日自动执行一次。"""
    if not svc.enabled(session):
        raise HTTPException(400, "尚未启用客户分级")
    a = svc.tick(session, "推进时钟")
    return {"as_of": a.ctx.as_of}


@router.get("/evidence")
def evidence(customer_id: str | None = None, session: Session = Depends(get_session)):
    q = select(QualEvidence).order_by(QualEvidence.id.desc())
    if customer_id:
        q = q.where(QualEvidence.customer_id == customer_id)
    cfg = svc.rules()
    superseded = svc.superseded_map(svc.assess(session))
    rows = list(session.exec(q).all())
    ids = {r.visit_id for r in rows if r.visit_id}
    sim = set(session.exec(select(CustomerVisit.id).where(CustomerVisit.id.in_(ids), CustomerVisit.is_simulated == True)).all()) if ids else set()  # noqa: E712
    return [{**svc.evidence_view(row, cfg, superseded), "simulated": row.visit_id in sim} for row in rows]


@router.get("/runs")
def runs(session: Session = Depends(get_session)):
    return [r.model_dump(exclude={"snapshot"}) for r in session.exec(select(QualRun).order_by(QualRun.id.desc())).all()]


@router.get("/runs/{run_id}")
def run(run_id: int, session: Session = Depends(get_session)):
    result = session.get(QualRun, run_id)
    if result is None:
        raise HTTPException(404, "重算记录不存在")
    return result


class WithdrawIn(BaseModel):
    reason: str


@router.post("/evidence/{evidence_id}/withdraw")
def withdraw(evidence_id: int, data: WithdrawIn, session: Session = Depends(get_session)):
    row = session.get(QualEvidence, evidence_id)
    if not row or row.status != QualEvidenceStatus.ACTIVE:
        raise HTTPException(404, "当前有效证据不存在")
    if not data.reason.strip():
        raise HTTPException(400, "请填写撤回理由")
    row.status, row.status_note = QualEvidenceStatus.WITHDRAWN, data.reason.strip()
    session.add(row)
    session.flush()
    svc.recompute(session, "证据撤回")
    session.commit()
    session.refresh(row)
    return row


class ContactIn(BaseModel):
    customer_id: str
    on_date: date
    channel: str
    person: str
    outcome: Literal["no_answer", "answered"]
    task_id: int | None = None
    note: str = ""


@router.post("/contacts")
def add_contact(data: ContactIn, session: Session = Depends(get_session)):
    if session.get(Customer, data.customer_id) is None:
        raise HTTPException(404, "客户不存在")
    if data.on_date > svc.clock(session) or not data.channel.strip() or not data.person.strip():
        raise HTTPException(400, "触达须填写对象、渠道和已经发生的日期")
    if data.task_id is not None:
        task = session.get(VerificationTask, data.task_id)
        if not task or task.customer_id != data.customer_id:
            raise HTTPException(400, "核实任务与客户不符")
    record = ContactLog(**data.model_dump())
    session.add(record)
    session.flush()
    svc.recompute(session, "触达记录")
    session.commit()
    session.refresh(record)
    return record


class ClockIn(BaseModel):
    as_of: date


@router.put("/replay-clock")
def set_clock(data: ClockIn, session: Session = Depends(get_session)):
    setting = session.get(Setting, svc.CLOCK)
    if not setting or not setting.value.get("as_of"):
        raise HTTPException(400, "仅样本回放可推进判定日")
    if data.as_of < svc.clock(session):
        raise HTTPException(400, "回放只能向前推进")
    setting.value = {**setting.value, "as_of": data.as_of.isoformat()}
    session.add(setting)
    session.flush()
    a = svc.recompute(session, "推进回放日期")
    session.commit()
    return {"as_of": a.ctx.as_of}


@router.get("/capacity")
def capacity_report(session: Session = Depends(get_session)):
    a = svc.assess(session)
    limit = session.get(PhaseLimit, "ALL")
    actions = [{"id": aid, **meta, "verify_action": a.eng.cfg.actions[aid].verify_action}
               for aid, meta in a.eng.catalog.items() if aid in a.eng.cfg.actions]
    used = {}
    spent = 0.0
    for row in svc.effective_spend(session, a.ctx.as_of):  # 方案生效即计入投入
        used[row["action_id"]] = used.get(row["action_id"], 0) + 1
        spent += row["cost_wan"]
    alloc = a.eng.cfg.allocation
    return capacity(actions, used, limit.budget_wan if limit and limit.budget_wan else 0, spent,
                    alloc["concentration_ratio"], alloc["quota_additions"])
