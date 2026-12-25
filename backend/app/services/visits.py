"""客户明细：一行就是一次拜访，也就是一条纪要。保存后按行抽取证据，按行作废、重抽，作废的证据留档。

- 客群编号、城市、名称、排除按客户统一（存在 Customer）；最近接触到备注各列按行（存在 CustomerVisit）。
- Customer 上的最近接触、已知信号、证据来源、当前状态、待核事项、备注随最近一次拜访同步：
  当前状态显示最近一次的，核实问题只用最近一次拜访的待核事项派。
- 新增一行、改一行的已知信号 / 证据来源 / 最近接触、补抽、客户信号改动 → 排队抽取（后台两次独立抽取 + 自动校验）。
- 删一行、删客户 → 证据标「已撤回」并写明原因，留档不删。
"""

from __future__ import annotations

import logging
from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from typing import Any

from sqlmodel import Session, select

from ..db import get_engine
from ..models import (
    Customer, CustomerVisit, QualArchive, QualEvidence, QualEvidenceStatus, RawNote, Segment, TaskStatus,
    VerificationTask,
)

logger = logging.getLogger(__name__)

UNIFIED = ("name", "segment_id", "city", "excluded")  # 按客户统一的列
ROW = ("last_contact", "known_signal", "source", "status", "pending_item", "note")  # 按行的列
REEXTRACT = ("known_signal", "source", "last_contact")  # 改了这几列要重抽

EDITED = "客户明细已修改"
ROW_DELETED = "客户明细这一行已删除"
CUSTOMER_DELETED = "客户已删除"
SIGNAL_EDITED = "客户信号已修改"

STATE_TEXT = {"none": "还没抽取", "running": "抽取中", "done": "已抽取", "failed": "抽取失败"}


# ---------- 读 ----------


def visits_of(session: Session, cid: str) -> list[CustomerVisit]:
    return list(session.exec(select(CustomerVisit).where(CustomerVisit.customer_id == cid)
                             .order_by(CustomerVisit.id)).all())


def latest(rows: list[CustomerVisit]) -> CustomerVisit | None:
    """最近一次拜访：最近接触最晚的；同一天取后记的。"""
    return max(rows, key=lambda v: (v.last_contact or date.min, v.id or 0), default=None)


def sync_customer(session: Session, cid: str) -> None:
    """把最近一次拜访的按行列同步到客户上（当前状态、待核事项等只看最近一次）。"""
    customer = session.get(Customer, cid)
    last = latest(visits_of(session, cid))
    if customer is None or last is None:
        return
    for key in ROW:
        setattr(customer, key, getattr(last, key))
    session.add(customer)


def summary_text(rows: list[dict]) -> str:
    """「下一步承诺 1 级、关键人角色 1 级」；没有抽出非 0 的维度时写「没抽出维度」。"""
    parts = []
    for r in rows:
        if r["status"] == QualEvidenceStatus.WITHDRAWN.value or r["kind"] != "dim" or not r["value"]:
            continue
        name = r["level_label"].split(" · ")[0]
        scope = f"（{r['scope_label']}）" if r.get("scope_label") else ""
        parts.append(f"{name}{scope} {r['value']} 级")
    return "、".join(dict.fromkeys(parts)) or "没抽出维度"


def list_rows(session: Session) -> list[dict]:
    """客户明细的全部行，附这一行抽出的证据（按记录号）。"""
    from . import qualification as qual

    cfg = qual.rules()
    customers = {c.id: c for c in session.exec(select(Customer)).all()}
    visits = list(session.exec(select(CustomerVisit).order_by(CustomerVisit.customer_id, CustomerVisit.id)).all())
    by_visit = defaultdict(list)
    superseded = qual.superseded_map(qual.assess(session)) if qual.enabled(session) else {}
    for row in session.exec(select(QualEvidence).where(QualEvidence.visit_id.is_not(None))
                            .order_by(QualEvidence.id.desc())).all():
        by_visit[row.visit_id].append(qual.evidence_view(row, cfg, superseded))
    count = defaultdict(int)
    for v in visits:
        count[v.customer_id] += 1
    out = []
    for v in visits:
        c = customers.get(v.customer_id)
        if c is None:
            continue
        evidence = by_visit.get(v.id, [])
        out.append({
            "visit_id": v.id, "id": c.id, "name": c.name, "segment_id": c.segment_id, "city": c.city,
            "excluded": c.excluded, **{k: getattr(v, k) for k in ROW},
            "rows_of_customer": count[c.id], "work_item_id": v.work_item_id,
            "is_simulated": v.is_simulated, "sim_batch_id": v.sim_batch_id,
            "extract_state": v.extract_state, "extract_state_text": STATE_TEXT.get(v.extract_state, v.extract_state),
            "extract_error": v.extract_error,
            "extracted": summary_text(evidence) if v.extract_state == "done" else "",
            "evidence": evidence,
        })
    return out


# ---------- 写 ----------


def _withdraw(session: Session, rows: list[QualEvidence], reason: str) -> list[QualEvidence]:
    out = []
    for row in rows:
        if row.status == QualEvidenceStatus.WITHDRAWN:
            if reason == CUSTOMER_DELETED and not row.status_note.endswith(CUSTOMER_DELETED):
                row.status_note = "；".join(filter(None, (row.status_note, CUSTOMER_DELETED)))
                session.add(row)
            continue
        row.status, row.status_note = QualEvidenceStatus.WITHDRAWN, reason
        session.add(row)
        out.append(row)
    return out


def withdraw_visit(session: Session, vid: int, reason: str) -> list[QualEvidence]:
    return _withdraw(session, list(session.exec(select(QualEvidence).where(QualEvidence.visit_id == vid)).all()), reason)


def queue(session: Session, visit: CustomerVisit) -> tuple[int, int]:
    """排队抽取这一行：记一次排队号，抽取结果只写回最新一次排队。"""
    visit.extract_seq = (visit.extract_seq or 0) + 1
    visit.extract_state, visit.extract_error = "running", ""
    session.add(visit)
    session.flush()
    return visit.id, visit.extract_seq


def regrade(session: Session, trigger: str) -> None:
    from . import qualification as qual

    if not qual.enabled(session):
        qual.initialize(session, replay=False)
    qual.recompute(session, trigger)


def parse_date(raw: Any) -> date:
    if type(raw) is date:  # CSV 导入会传已解析的日期
        return raw
    if isinstance(raw, str) and len(raw) == 10:
        try:
            parsed = date.fromisoformat(raw)
            if parsed.isoformat() == raw:
                return parsed
        except ValueError:
            pass
    raise VisitError("拜访日期格式不对，请按 YYYY-MM-DD 填写有效日期")


def _coerce(data: dict[str, Any]) -> dict[str, Any]:
    out = {}
    for k, v in data.items():
        if k == "last_contact":
            v = None if v in ("", None) else parse_date(v)
        elif k == "excluded":
            v = v.lower() in ("1", "true", "yes", "是") if isinstance(v, str) else bool(v)
        elif k in UNIFIED + ROW:
            v = "" if v is None else str(v).strip()
            if k == "known_signal" and len(v) > 4000:
                raise VisitError("客户原话不能超过 4000 字，请保留本次拜访的关键信息")
        else:
            continue
        out[k] = v
    return out


class VisitError(ValueError):
    pass


CSV_COLUMNS = ["visit_id", "id", "name", "segment_id", "city", "last_contact", "known_signal", "source", "status",
               "pending_item", "note", "excluded", "simulated"]  # simulated：模拟反馈标记，导出再导入不丢


def export_rows(session: Session) -> list[dict]:
    customers = {c.id: c for c in session.exec(select(Customer)).all()}
    out = []
    for v in session.exec(select(CustomerVisit).order_by(CustomerVisit.customer_id, CustomerVisit.id)).all():
        c = customers.get(v.customer_id)
        if c is None:
            continue
        out.append({"visit_id": v.id, "id": c.id, **{k: getattr(c, k) for k in UNIFIED}, **{k: getattr(v, k) for k in ROW},
                    "simulated": "是" if v.is_simulated else ""})
    return out


def import_rows(session: Session, rows: list[dict], mode: str = "upsert") -> tuple[int, list[tuple[int, int]]]:
    """导入客户明细 CSV：同一客户ID可以多行；按客户统一的列不一致就报错，整批不写。
    带记录号且记录存在的行按行修改，其余行新增一次拜访。mode=replace 时表里没有的行和客户删除（证据作废留档）。"""
    numbered = []
    errors = []
    for i, raw in enumerate(rows, start=2):
        cid = str(raw.get("id") or "").strip()
        if not cid:
            errors.append(f"第 {i} 行：缺客户ID")
            continue
        try:
            fields = _coerce(raw)
        except ValueError as e:
            errors.append(f"第 {i} 行：{e}")
            continue
        numbered.append((i, {**fields, "id": cid, "visit_id": str(raw.get("visit_id") or "").strip(),
                             "simulated": str(raw.get("simulated") or "").strip() in ("是", "1", "true", "True")}))
    errors += check_unified(numbered)
    if errors:
        raise VisitError("；".join(errors[:20]))
    jobs = []
    kept = set()
    for i, row in numbered:
        try:
            vid = int(row["visit_id"]) if row["visit_id"] else None
            visit = session.get(CustomerVisit, vid) if vid else None
            if visit is not None and visit.customer_id == row["id"]:
                jobs += update_visit(session, visit.id, row, recompute=False)
                kept.add(visit.id)
            else:
                visit, new = create_visit(session, row)
                jobs += new
                kept.add(visit.id)
            if row["simulated"] and not visit.is_simulated:  # 回导的模拟数据保留标记
                visit.is_simulated, visit.sim_generator = True, visit.sim_generator or "import"
                session.add(visit)
        except (VisitError, ValueError) as e:
            raise VisitError(f"第 {i} 行：{e}") from e
    if mode == "replace":
        listed = {row["id"] for _, row in numbered}
        for c in list(session.exec(select(Customer)).all()):
            if c.id not in listed:
                delete_customer(session, c.id, recompute=False)
        for v in list(session.exec(select(CustomerVisit)).all()):
            if v.id not in kept:
                delete_visit(session, v.id, recompute=False)
    session.flush()
    regrade(session, "导入客户明细")
    return len(numbered), jobs


def check_unified(rows: list[tuple[int, dict]]) -> list[str]:
    """同一客户的各行，按客户统一的列必须一致。"""
    seen: dict[str, dict] = {}
    errors = []
    for i, row in rows:
        cid = row.get("id")
        unified = {k: row[k] for k in UNIFIED if k in row}
        if cid in seen:
            diff = [k for k in unified if k in seen[cid] and unified[k] != seen[cid][k]]
            if diff:
                errors.append(f"第 {i} 行：客户 {cid} 的{'、'.join(LABELS[k] for k in diff)}与前面的行不一致"
                              "（客群编号、城市、名称、排除按客户统一）")
            seen[cid].update(unified)
        else:
            seen[cid] = unified
    return errors


LABELS = {"id": "客户ID", "name": "名称", "segment_id": "客群编号", "city": "城市", "excluded": "排除",
          "last_contact": "最近接触", "known_signal": "已知信号", "source": "证据来源", "status": "当前状态",
          "pending_item": "待核事项", "note": "备注"}


def _apply_customer(session: Session, cid: str, data: dict) -> Customer:
    customer = session.get(Customer, cid)
    unified = {k: data[k] for k in UNIFIED if k in data}
    if customer is None:
        if not unified.get("segment_id"):
            raise VisitError(f"新客户 {cid} 要填客群编号")
        customer = Customer(id=cid, **unified)
    else:
        for k, v in unified.items():
            if k == "segment_id" and not v:
                continue
            setattr(customer, k, v)
    if session.get(Segment, customer.segment_id) is None:
        raise VisitError(f"客群编号 {customer.segment_id} 不存在")
    Customer.model_validate(customer.model_dump())
    session.add(customer)
    session.flush()
    return customer


def create_visit(session: Session, data: dict) -> tuple[CustomerVisit, list[tuple[int, int]]]:
    """新增一行：已有客户ID = 记一次拜访；新客户ID = 新增客户和它的第一次拜访。返回 (这一行, 待抽取)。"""
    cid = str(data.get("id") or "").strip()
    if not cid:
        raise VisitError("请填写客户ID")
    fields = _coerce(data)
    _apply_customer(session, cid, fields)
    visit = CustomerVisit(customer_id=cid, **{k: fields[k] for k in ROW if k in fields})
    session.add(visit)
    session.flush()
    sync_customer(session, cid)
    return visit, [queue(session, visit)]


def update_visit(session: Session, vid: int, data: dict, *, recompute: bool = True) -> list[tuple[int, int]]:
    """改一行。按客户统一的列一起改这家客户的所有行；改了已知信号、证据来源或最近接触，作废这一行的证据再重抽。"""
    visit = session.get(CustomerVisit, vid)
    if visit is None:
        raise LookupError("记录不存在")
    fields = _coerce(data)
    customer = session.get(Customer, visit.customer_id)
    before = {k: getattr(customer, k) for k in UNIFIED}
    _apply_customer(session, visit.customer_id, fields)
    changed = [k for k in ROW if k in fields and getattr(visit, k) != fields[k]]
    if visit.work_item_id is not None and "last_contact" in changed:
        from ..models import WorkItem
        from .work_items import feedback_limit

        item = session.get(WorkItem, visit.work_item_id)
        if not fields["last_contact"]:
            raise VisitError("行动反馈要有拜访日期")
        limit = feedback_limit(session)
        if fields["last_contact"] > limit:
            raise VisitError(f"反馈日期不能晚于 {limit}")
        if item and item.start_date and fields["last_contact"] < item.start_date:
            raise VisitError(f"行动反馈的日期不能早于这条行动的开始日 {item.start_date}")
    for k in changed:
        setattr(visit, k, fields[k])
    session.add(visit)
    session.flush()
    sync_customer(session, visit.customer_id)
    if not any(k in REEXTRACT for k in changed):
        if recompute and (changed or any(getattr(customer, k) != before[k] for k in UNIFIED)):
            regrade(session, "客户明细修改")
        return []
    withdraw_visit(session, vid, EDITED)
    jobs = [queue(session, visit)]
    session.flush()
    if recompute:
        regrade(session, "客户明细修改")
    return jobs


def retry_visit(session: Session, vid: int) -> list[tuple[int, int]]:
    """补抽：AI 没连上或抽取失败后再抽一次。"""
    visit = session.get(CustomerVisit, vid)
    if visit is None:
        raise LookupError("记录不存在")
    if visit.extract_state in ("running", "done"):
        return []
    return [queue(session, visit)]


def delete_visit(session: Session, vid: int, *, recompute: bool = True) -> dict:
    """删一行：作废这一行的证据（留档）。删掉的是这家客户最后一行时，客户一并删除。"""
    visit = session.get(CustomerVisit, vid)
    if visit is None:
        raise LookupError("记录不存在")
    cid = visit.customer_id
    if len(visits_of(session, cid)) <= 1:
        if visit.work_item_id is not None:  # 删反馈不能连客户一起删
            raise VisitError("这条拜访是行动反馈，也是这家客户仅剩的一条拜访，删掉会连客户一起删除，未删除")
        return delete_customer(session, cid, recompute=recompute)
    withdraw_visit(session, vid, ROW_DELETED)
    session.delete(visit)
    session.flush()
    sync_customer(session, cid)
    session.flush()
    if recompute:
        regrade(session, "客户明细删除一行")
    return {"ok": True, "customer_deleted": False}


def delete_customer(session: Session, cid: str, *, recompute: bool = True) -> dict:
    """删整个客户：全部证据作废留档（写明「客户已删除」），核实任务关闭留档，客户明细各行删除。"""
    customer = session.get(Customer, cid)
    if customer is None:
        raise LookupError("客户不存在")
    withdrawn = _withdraw(session, list(session.exec(select(QualEvidence).where(QualEvidence.customer_id == cid)).all()),
                          CUSTOMER_DELETED)
    closed = 0
    for task in session.exec(select(VerificationTask).where(VerificationTask.customer_id == cid)).all():
        if task.status in (TaskStatus.TODO, TaskStatus.DOING):
            task.status = TaskStatus.CANCELLED
            task.result = (task.result + "；" if task.result else "") + CUSTOMER_DELETED
            closed += 1
        # 保留关闭的历史任务。今后若重新录入同一客户 ID，核实任务另建记录。
        if task.key:
            task.key = f"deleted:{task.id}:{task.key}"
        session.add(task)
    from . import work_items

    work_items.close_customer(session, cid, CUSTOMER_DELETED)
    for visit in visits_of(session, cid):
        session.delete(visit)
    archive = session.get(QualArchive, cid)
    if archive:
        session.delete(archive)
    session.delete(customer)
    session.flush()
    if recompute:
        regrade(session, "客户删除")
    return {"ok": True, "customer_deleted": True, "withdrawn": len(withdrawn), "tasks_closed": closed}


def segment_impact(session: Session, sid: str) -> dict:
    customers = list(session.exec(select(Customer.id).where(Customer.segment_id == sid)).all())
    visits = list(session.exec(select(CustomerVisit.id).where(CustomerVisit.customer_id.in_(customers))).all()) if customers else []
    return {"segment_id": sid, "customers": len(customers), "visits": len(visits)}


def segment_changed(session: Session, sid: str, *, recompute: bool = True) -> list[tuple[int, int]]:
    """客户信号改了：这个客群所有客户的所有行先作废、再重抽（留档）。"""
    customers = list(session.exec(select(Customer.id).where(Customer.segment_id == sid)).all())
    if not customers:
        return []
    jobs = []
    for visit in session.exec(select(CustomerVisit).where(CustomerVisit.customer_id.in_(customers))
                              .order_by(CustomerVisit.id)).all():
        withdraw_visit(session, visit.id, SIGNAL_EDITED)
        jobs.append(queue(session, visit))
    session.flush()
    if recompute:
        regrade(session, "客户信号修改")
    return jobs


def fixture_visit(session: Session, cid: str, note) -> CustomerVisit | None:
    """样本回放：纪要挂到客户明细里同一客户、原文相同的那一行。"""
    return next((v for v in visits_of(session, cid) if v.known_signal == note.text), None)


def reset_interrupted(session: Session) -> None:
    """服务重启后释放中断的模拟批次和抽取任务，允许重新生成或补抽。"""
    from ..models import SimBatch, now

    for batch in session.exec(select(SimBatch).where(SimBatch.state == "running")).all():
        batch.state, batch.error, batch.finished_at = "failed", "服务重启，模拟生成中断，请重新生成", now()
        session.add(batch)
    for visit in session.exec(select(CustomerVisit).where(CustomerVisit.extract_state == "running")).all():
        visit.extract_state, visit.extract_error = "failed", "服务重启，抽取中断，请补抽"
        session.add(visit)
    session.commit()


def migrate_visits(session: Session) -> None:
    """旧库没有客户明细的行：每家客户按原字段建一行，已有证据挂上去；旧的手工录入纪要各建一行。"""
    from .qualification import replay_fixture

    if session.exec(select(CustomerVisit)).first() is not None:
        return
    customers = list(session.exec(select(Customer)).all())
    if not customers:
        return
    replayed_notes = set()
    if session.exec(select(QualEvidence.id).where(QualEvidence.origin == "fixture")).first() is not None:
        replayed_notes = {(n["customer_id"], n["text"], date.fromisoformat(n["date"])) for n in replay_fixture()["notes"]}
    for c in customers:
        visit = CustomerVisit(customer_id=c.id, **{k: getattr(c, k) for k in ROW})
        session.add(visit)
        session.flush()
        rows = list(session.exec(select(QualEvidence).where(QualEvidence.customer_id == c.id,
                                                            QualEvidence.raw_text_id.is_(None))).all())
        for row in rows:
            row.visit_id = visit.id
            session.add(row)
        if rows or (c.id, visit.known_signal, visit.last_contact) in replayed_notes:
            visit.extract_state = "done"
        notes = defaultdict(list)
        for row in session.exec(select(QualEvidence).where(QualEvidence.customer_id == c.id,
                                                           QualEvidence.raw_text_id.is_not(None))).all():
            notes[row.raw_text_id].append(row)
        for raw_id, rows in notes.items():
            raw = session.get(RawNote, raw_id)
            extra = CustomerVisit(customer_id=c.id, last_contact=raw.source_date if raw else None,
                                  known_signal=raw.text if raw else "", source=raw.source_type if raw else "",
                                  extract_state="done")
            session.add(extra)
            session.flush()
            for row in rows:
                row.visit_id = extra.id
                session.add(row)
        session.flush()
        sync_customer(session, c.id)
    session.commit()


# ---------- 抽取（后台） ----------


@dataclass
class Prepared:
    visit_id: int
    seq: int
    customer_id: str
    segment_id: str
    text: str
    source: str
    fact_date: date | None
    channel: str
    reported: bool
    background: str
    error: str = ""


def prepare(vid: int, seq: int) -> Prepared | None:
    """读出这一行要交给模型的内容；行已删除或又排了新的抽取时返回 None。"""
    from ..ai.extract import background_text
    from . import qualification as qual

    with Session(get_engine()) as session:
        visit = session.get(CustomerVisit, vid)
        if visit is None or visit.extract_seq != seq:
            return None
        customer = session.get(Customer, visit.customer_id)
        if customer is None:
            return None
        eng = qual.engine(session)
        channel, reported = eng.source_channel(visit.source)
        day = visit.last_contact
        prep = Prepared(vid, seq, customer.id, customer.segment_id, visit.known_signal, visit.source or "未注明",
                        day, channel, reported, background_text(session.get(Segment, customer.segment_id)))
        if not visit.known_signal.strip():
            prep.error = "已知信号为空，没有可抽取的原话"
        elif not day:
            prep.error = "请填写这次拜访的最近接触日期"
        return prep


def call_model(prep: Prepared):
    """两次独立抽取（不写库）。"""
    from types import SimpleNamespace

    from ..ai.extract import extraction_runs
    from . import qualification as qual

    with Session(get_engine()) as session:
        eng = qual.engine(session)
    runs, _meta = extraction_runs(eng, SimpleNamespace(id=prep.customer_id), prep.text, prep.fact_date,
                                  "reported" if prep.reported else prep.channel, prep.background)
    return runs


def error_text(exc: Exception) -> str:
    from ..ai.llm import LlmError, LlmNotConfigured

    if isinstance(exc, LlmNotConfigured):
        return "AI 没连上（模型未配置），连上后可以补抽"
    if isinstance(exc, LlmError):
        return "AI 没能完成抽取，可以补抽"
    return "抽取出错，可以补抽"


def mark_failed(vid: int, seq: int, error: str) -> None:
    with Session(get_engine()) as session:
        visit = session.get(CustomerVisit, vid)
        if not visit or visit.extract_seq != seq or visit.extract_state != "running":
            return
        visit.extract_state, visit.extract_error = "failed", error
        session.add(visit)
        session.commit()


def finish(prep: Prepared, runs) -> None:
    """写回抽取结果：通过校验的证据自动生效并重算；失败则这一行标「抽取失败」，数据照存。"""
    from ..rules.qualification import Note
    from . import qualification as qual

    with Session(get_engine()) as session:
        visit = session.get(CustomerVisit, prep.visit_id)
        if visit is None or visit.extract_seq != prep.seq or visit.extract_state != "running":
            return
        if not qual.enabled(session):
            qual.initialize(session, replay=False)
        eng = qual.engine(session)
        raw = RawNote(source_type=prep.source, source_date=prep.fact_date, text=prep.text)
        session.add(raw)
        session.flush()
        parents = {}
        for old in session.exec(select(QualEvidence).where(QualEvidence.visit_id == prep.visit_id,
                                                           QualEvidence.status == QualEvidenceStatus.WITHDRAWN)
                                .order_by(QualEvidence.id)).all():
            parents[(old.kind, old.dimension, old.scope_key)] = old
        note = Note(str(raw.id), prep.customer_id, prep.source, prep.fact_date, prep.text,
                    channel=prep.channel, reported=prep.reported, segment_id=prep.segment_id)
        qual.write_note(session, eng, note, runs, origin="llm", raw_id=raw.id, visit_id=prep.visit_id, parents=parents)
        visit.extract_state, visit.extract_error = "done", ""
        session.add(visit)
        session.flush()
        qual.recompute(session, "客户明细自动抽取")
        session.commit()


async def run_jobs(lock, jobs: list[tuple[int, int]]) -> None:
    """后台逐行抽取：调模型不占写锁，写回结果时与其他写请求串行。"""
    import asyncio

    for vid, seq in jobs:
        try:
            prep = await asyncio.to_thread(prepare, vid, seq)
            if prep is None:
                continue
            if prep.error:
                error = prep.error
            else:
                runs = await asyncio.to_thread(call_model, prep)
                async with lock:
                    await asyncio.to_thread(finish, prep, runs)
                continue
        except Exception as exc:  # noqa: BLE001  单行失败不阻断下一行
            logger.warning("拜访 %s 抽取失败 (%s)", vid, type(exc).__name__)
            error = error_text(exc)
        try:
            async with lock:
                await asyncio.to_thread(mark_failed, vid, seq, error)
        except Exception:  # noqa: BLE001
            logger.exception("无法写入拜访 %s 的抽取状态", vid)
