"""旧的方案版本与资源账：只读留档。

方案分析上线后，方案生成即生效、计入投入（/api/analyses），不再有草案审批、预留、锁定、解约。
旧版本和旧资源账记录保留可查，新建、审批、重算、登记一律停用。"""

from __future__ import annotations

from datetime import date
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlmodel import Session, select

from ..db import get_session
from ..models import LedgerEntry, LedgerState, PlanVersion, VersionStatus
from ..rules.qualification import RESOURCE_UNITS
from ..services import qualification as qual
from ..services import versions as svc

router = APIRouter(prefix="/api", tags=["方案版本与资源账（只读留档）"])
RETIRED = "方案版本和资源账登记已停用：请在「方案分析」里分析，方案生成即生效、计入投入；旧记录只读留档"


def _retired():
    raise HTTPException(410, RETIRED)


def _out(v: PlanVersion, session: Session, detail: bool = False) -> dict:
    d = v.model_dump(mode="json", exclude={"inputs"} if not detail else set())
    cur = svc.current_approved(session)
    d["is_current"] = bool(cur and cur.id == v.id)
    if detail and v.status == VersionStatus.DRAFT:
        d["stale"] = svc.is_stale(session, v)
    return d


def _get(session: Session, vid: int) -> PlanVersion:
    v = session.get(PlanVersion, vid)
    if v is None:
        raise HTTPException(404, "版本不存在")
    return v


@router.get("/versions")
def list_versions(session: Session = Depends(get_session)):
    return [_out(v, session) for v in session.exec(select(PlanVersion).order_by(PlanVersion.id.desc())).all()]


class FromScenarioIn(BaseModel):
    scenario_id: int
    name: Optional[str] = None


@router.post("/versions")
def create_version(data: FromScenarioIn, session: Session = Depends(get_session)):
    _retired()


@router.get("/versions/compare")
def compare_versions(a: int, b: int, session: Session = Depends(get_session)):
    va, vb = _get(session, a), _get(session, b)
    return {"a": _out(va, session), "b": _out(vb, session), "diff": svc.version_diff(session, va, vb)}


@router.get("/versions/{vid}")
def get_version(vid: int, session: Session = Depends(get_session)):
    v = _get(session, vid)
    out = _out(v, session, detail=True)
    if v.parent_id:
        out["parent_diff"] = svc.version_diff(session, _get(session, v.parent_id), v)
    return out


class ApproveIn(BaseModel):
    reason: str
    approver: str = ""


@router.post("/versions/{vid}/approve")
def approve_version(vid: int, data: ApproveIn, session: Session = Depends(get_session)):
    _retired()


class RecalcIn(BaseModel):
    note: str = ""


@router.post("/versions/{vid}/recalc")
def recalc_version(vid: int, data: RecalcIn, session: Session = Depends(get_session)):
    _retired()


@router.delete("/versions/{vid}")
def delete_version(vid: int, session: Session = Depends(get_session)):
    _retired()


@router.get("/ledger")
def list_ledger(all: bool = False, session: Session = Depends(get_session)):
    cur = svc.current_approved(session)
    q = select(LedgerEntry).order_by(LedgerEntry.period, LedgerEntry.action_id, LedgerEntry.customer_id)
    # 解约规则（审批人、能撤的时段、解约费）读 rules.yaml，页面据此默认审批人、显示单位
    policy = {**qual.commitment_policy(), "resource_units": RESOURCE_UNITS}
    if not all:
        if cur is None:
            return {"version_id": None, "entries": [], "policy": policy}
        q = q.where(LedgerEntry.version_id == cur.id)
    return {"version_id": cur.id if cur else None, "entries": session.exec(q).all(), "policy": policy}


class LedgerIn(BaseModel):
    state: LedgerState
    actual: Optional[dict] = None
    approver: str = ""
    note: str = ""
    completed_date: date | None = None


@router.put("/ledger/{eid}")
def update_ledger(eid: int, data: LedgerIn, session: Session = Depends(get_session)):
    _retired()