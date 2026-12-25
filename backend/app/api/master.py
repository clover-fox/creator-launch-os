"""主数据：资源上限、客群、资源动作、客户的增删改查，CSV 导入导出，样例数据。"""

from __future__ import annotations

import csv
import io
from datetime import date
from typing import Any

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, UploadFile
from fastapi.responses import StreamingResponse
from sqlmodel import Session, SQLModel, select

from ..db import get_session
from ..models import Action, Customer, PhaseLimit, Scenario, Segment
from ..services import visits
from ..services.sample import load_sample
from .visits import schedule

router = APIRouter(prefix="/api/data", tags=["主数据"])

TABLES: dict[str, type[SQLModel]] = {
    "limits": PhaseLimit,
    "segments": Segment,
    "actions": Action,
    "customers": Customer,
}


def _model(table: str) -> type[SQLModel]:
    if table not in TABLES:
        raise HTTPException(404, f"未知数据表 {table}")
    return TABLES[table]


def _coerce(model: type[SQLModel], data: dict[str, Any]) -> dict[str, Any]:
    """把前端/CSV 传来的空字符串转为 None，日期字符串转为 date。"""
    fields = model.model_fields
    out = {}
    for k, v in data.items():
        if k not in fields:
            continue
        if v == "" and k not in ("name", "note", "status", "city", "known_signal", "to_verify", "source", "pending_item"):
            v = None
        ann = str(fields[k].annotation)
        if v is not None and "date" in ann and "datetime" not in ann and isinstance(v, str):
            v = date.fromisoformat(v)
        if v is not None and "bool" in ann and isinstance(v, str):
            v = v.lower() in ("1", "true", "yes", "是")
        out[k] = v
    return out


def _invalidate_scenarios(session: Session) -> None:
    """主数据变了，已保存的求解结果作废，需要重算。"""
    for sc in session.exec(select(Scenario)).all():
        if sc.result is not None:
            sc.result = None
            sc.explanation = ""
            session.add(sc)


@router.get("/{table}")
def list_rows(table: str, signals_only: bool = False, session: Session = Depends(get_session)):
    model = _model(table)
    query = select(model)
    if model is Segment and signals_only:
        query = query.where(Segment.signal_deleted.is_(False))
    return session.exec(query).all()


def _writable(table: str) -> type[SQLModel]:
    model = _model(table)
    if model is Customer:
        raise HTTPException(400, "客户明细按行增删改：/api/data/visits")
    return model


SEGMENT_FIELDS = ("name", "known_signal", "to_verify")


def _remove_signal(segment: Segment) -> None:
    segment.known_signal = segment.to_verify = ""
    segment.signal_deleted = True


@router.post("/{table}")
def create_row(table: str, data: dict, request: Request, background: BackgroundTasks,
               session: Session = Depends(get_session)):
    model = _writable(table)
    row = model.model_validate(_coerce(model, data))
    pk = getattr(row, "id")
    existing = session.get(model, pk)
    if isinstance(existing, Segment) and existing.signal_deleted:
        for key in SEGMENT_FIELDS:
            setattr(existing, key, getattr(row, key))
        existing.signal_deleted = False
        row = existing
    elif existing:
        raise HTTPException(400, f"编号 {pk} 已存在")
    session.add(row)
    session.flush()
    jobs = visits.segment_changed(session, pk) if model is Segment else []
    _invalidate_scenarios(session)
    session.commit()
    session.refresh(row)
    schedule(request, background, jobs)
    return row


@router.put("/{table}/{row_id}")
def update_row(table: str, row_id: str, data: dict, request: Request, background: BackgroundTasks,
               session: Session = Depends(get_session)):
    model = _writable(table)
    row = session.get(model, row_id)
    if not row:
        raise HTTPException(404, "记录不存在")
    before = row.model_dump()
    for k, v in _coerce(model, data).items():
        if k not in ("id", "signal_deleted"):
            setattr(row, k, v)
    model.model_validate(row.model_dump())
    session.add(row)
    session.flush()
    jobs = []
    if model is Segment and not row.signal_deleted and any(before[k] != getattr(row, k) for k in SEGMENT_FIELDS):
        jobs = visits.segment_changed(session, row_id)
    _invalidate_scenarios(session)
    session.commit()
    session.refresh(row)
    schedule(request, background, jobs)
    return row


@router.delete("/{table}/{row_id}")
def delete_row(table: str, row_id: str, request: Request, background: BackgroundTasks,
               session: Session = Depends(get_session)):
    model = _writable(table)
    row = session.get(model, row_id)
    if not row or isinstance(row, Segment) and row.signal_deleted:
        raise HTTPException(404, "记录不存在")
    jobs = []
    if isinstance(row, Segment):
        _remove_signal(row)
        session.add(row)
        session.flush()
        jobs = visits.segment_changed(session, row_id)
    else:
        session.delete(row)
    _invalidate_scenarios(session)
    session.commit()
    schedule(request, background, jobs)
    return {"ok": True}


@router.get("/export/{table}.csv")
def export_csv(table: str, session: Session = Depends(get_session)):
    model = _model(table)
    if model is Customer:  # 客户明细导出所有行（一行一次拜访），visit_id 是记录号
        cols = visits.CSV_COLUMNS
        dicts = visits.export_rows(session)
    elif model is Segment:
        cols = ["id", *SEGMENT_FIELDS]
        dicts = [r.model_dump() for r in session.exec(select(Segment).where(Segment.signal_deleted.is_(False))).all()]
    else:
        cols = list(model.model_fields.keys())
        dicts = [r.model_dump(mode="json") for r in session.exec(select(model)).all()]
    buf = io.StringIO()
    buf.write("﻿")
    w = csv.writer(buf)
    w.writerow(cols)
    for d in dicts:
        w.writerow(["" if d.get(c) is None else d.get(c) for c in cols])
    buf.seek(0)
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f"attachment; filename={table}.csv"},
    )


@router.post("/import/{table}")
async def import_csv(table: str, file: UploadFile, request: Request, background: BackgroundTasks,
                     mode: str = "upsert", preview: bool = False, session: Session = Depends(get_session)):
    """导入与导出格式相同的 CSV。mode=upsert 按编号新增或覆盖；mode=replace 先清空再导入。
    客户明细同一客户ID可以多行；客户信号改了的客群，重抽这个客群所有客户的所有行。"""
    model = _model(table)
    text = (await file.read()).decode("utf-8-sig")
    reader = csv.DictReader(io.StringIO(text))
    if preview and model is not Segment:
        raise HTTPException(400, "只有客户信号支持预览受影响的客户数")
    if model is Customer:
        rows = [{k.strip(): (v or "").strip() for k, v in raw.items() if k} for raw in reader]
        try:
            count, jobs = visits.import_rows(session, rows, mode)
        except (visits.VisitError, ValueError) as e:
            session.rollback()
            raise HTTPException(400, {"message": "导入失败，未写入任何数据", "errors": str(e).split("；")}) from e
        _invalidate_scenarios(session)
        session.commit()
        schedule(request, background, jobs)
        return {"imported": count}
    before = {r.id: r.model_dump() for r in session.exec(select(Segment)).all()} if model is Segment else {}
    if mode == "replace" and model is not Segment:
        for r in session.exec(select(model)).all():
            session.delete(r)
        session.flush()
    count = 0
    errors = []
    imported_ids = set()
    for i, raw in enumerate(reader, start=2):
        try:
            data = _coerce(model, {k.strip(): (v or "").strip() for k, v in raw.items() if k})
            if model is Segment:
                data["signal_deleted"] = False
            existing = session.get(model, data.get("id"))
            if existing:
                for k, v in data.items():
                    setattr(existing, k, v)
                model.model_validate(existing.model_dump())
                session.add(existing)
            else:
                session.add(model.model_validate(data))
            imported_ids.add(data["id"])
            count += 1
        except Exception as e:  # noqa: BLE001
            errors.append(f"第 {i} 行：{e}")
    if errors:
        session.rollback()
        raise HTTPException(400, {"message": "导入失败，未写入任何数据", "errors": errors[:20]})
    jobs = []
    if model is Segment:
        if mode == "replace":
            for sid in before.keys() - imported_ids:
                _remove_signal(session.get(Segment, sid))
        session.flush()
        after = {r.id: r.model_dump() for r in session.exec(select(model)).all()}
        changed = [sid for sid, new in sorted(after.items()) if sid not in before or
                   any(before[sid][key] != new[key] for key in (*SEGMENT_FIELDS, "signal_deleted"))]
        if preview:
            impacts = [visits.segment_impact(session, sid) for sid in changed]
            session.rollback()
            return {"impacts": impacts}
        for sid in changed:
            jobs += visits.segment_changed(session, sid, recompute=False)
        if jobs:
            visits.regrade(session, "导入客户信号")
    _invalidate_scenarios(session)
    session.commit()
    schedule(request, background, jobs)
    return {"imported": count}


sample_router = APIRouter(prefix="/api/sample-data", tags=["样例数据"])


@sample_router.post("/load")
def load_sample_data(session: Session = Depends(get_session)):
    """清空数据后加载客户分级样本（2026-11-18 回放）。"""
    return load_sample(session)


@sample_router.post("/reset")
def reset_demo_data(session: Session = Depends(get_session)):
    """一键重置演示数据：先把当前库备份到 data/backups/，再恢复样例初始状态（rules.yaml 不动，不调用模型）。"""
    from ..services.reset import ResetError, reset_demo

    try:
        return reset_demo(session)
    except ResetError as e:
        session.rollback()
        raise HTTPException(400, str(e)) from e
