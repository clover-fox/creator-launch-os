"""客群权重：查看、保存、修改记录、恢复上一版。保存后已算过的试算场景立刻按新权重重算。"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlmodel import Session

from ..db import get_session
from ..services import qualification as qual
from ..services import weights as svc

router = APIRouter(prefix="/api/segment-weights", tags=["客群权重"])


def _state(session: Session) -> dict:
    table = svc.weights(session)
    last = svc.history(session, 1)
    a = qual.assess(session)
    # 每家客户的原始分（八个维度相加）和客群，页面据此实时预览改权重后的名次
    customers = [{"customer_id": cid, "name": st.name, "segment_id": st.segment_id,
                  "raw_score": a.decider.rank(st)} for cid, st in a.states.items()]
    return {
        "segments": [{"segment_id": s.id, "name": s.name, "weight": table[s.id]} for s in svc.segments(session)],
        "min": svc.MIN, "max": svc.MAX, "default": svc.DEFAULT,
        "customers": customers,
        "can_restore": bool(last),
        "last_change": last[0] if last else None,
    }


@router.get("")
def get_weights(session: Session = Depends(get_session)):
    return _state(session)


class WeightsIn(BaseModel):
    weights: dict[str, float | str]


@router.put("")
def save_weights(data: WeightsIn, session: Session = Depends(get_session)):
    try:
        log = svc.save(session, data.weights)
    except svc.WeightError as e:
        raise HTTPException(400, str(e)) from None
    session.commit()
    solved = svc.resolve_scenarios(session) if log else 0
    return {**_state(session), "changed": bool(log), "resolved_scenarios": solved}


@router.get("/history")
def weight_history(session: Session = Depends(get_session)):
    return svc.history(session)


@router.post("/restore")
def restore(session: Session = Depends(get_session)):
    try:
        svc.restore_previous(session)
    except svc.WeightError as e:
        raise HTTPException(400, str(e)) from None
    session.commit()
    solved = svc.resolve_scenarios(session)
    return {**_state(session), "changed": True, "resolved_scenarios": solved}
