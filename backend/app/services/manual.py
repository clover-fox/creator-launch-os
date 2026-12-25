"""按拜访修订维度证据。只将有变动的判定写成新版本，不改原抽取记录和旁证。"""

from __future__ import annotations

import hashlib
import json
from datetime import date

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt
from sqlmodel import Session, select

from ..models import Customer, CustomerVisit, QualEvidence, QualEvidenceStatus, RawNote
from ..rules.qualification import Claim, Engine, Gates, Note, State, element_label
from . import qualification as qual


class Conflict(Exception):
    pass


class Edit(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    id: StrictInt | None = None
    dimension: str
    value: StrictInt
    quote: str
    action: str = ""
    elements: dict[str, str] = Field(default_factory=dict)
    role: str = ""
    speaker: str = ""
    fact_date: date | None = None
    reported: StrictBool = False
    covers: list[str] = Field(default_factory=list)
    corrects: StrictBool = False


class Revision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: str
    changes: list[Edit] = Field(default_factory=list)
    remove_ids: list[StrictInt] = Field(default_factory=list)


def _fields(eng: Engine, dim: str, value: int) -> list[str]:
    """需要用户从原话中摘录的要素。肯定词、完成词等由引文校验。"""
    if dim == "B" and value:
        return ["project", "period"]
    fields = []
    for key in eng.elements_for(dim, value):
        if key == "dept_or_approver":
            fields.extend(["dept", "approver"])
        elif key not in ("action", "role_or_referral", "usage_match", "done") and key not in eng.val["affirmation_vocab"]:
            fields.append(key)
    return fields


def _options(eng: Engine, customer: Customer) -> dict:
    gates = Gates(eng)
    state = State(customer.id, customer.segment_id)
    catalog = {aid: spec.short or spec.name for aid, spec in eng.cfg.actions.items() if gates.applies(aid, state)}
    actions = {}
    for label, spec in eng.cfg.m_actions.items():
        aid = eng.map_action(label, customer.segment_id)
        if aid in catalog or (not aid and (not spec.get("catalog") or spec.get("method"))):
            actions[label] = aid or label
    return {"actions": actions, "catalog": catalog, "members": eng.orgs.get(customer.id, {}).get("members", [])}


def _prefill(eng: Engine, row: QualEvidence, visit: CustomerVisit, customer: Customer) -> Edit:
    """还原本条证据使用的要素，不把同一纪要其他动作的要素串过来。"""
    src = row.extraction or {}
    claim = src.get("manual")
    if not claim:
        for run in src.get("runs", []):
            for raw in run:
                if raw.get("kind", "dim") != "dim" or raw.get("dim") != row.dimension:
                    continue
                note = Note(row.note_ref, customer.id, visit.source, visit.last_contact, visit.known_signal)
                if eng.claim_key(eng.clean_claim(note, Claim.from_dict(raw)), customer.segment_id) == row.scope_key:
                    claim = raw
                    break
            if claim:
                break
    claim = claim or {}
    values = {**(row.tags or {}), **(claim.get("elements") or {})}
    if row.dimension == "B" and "|" in row.scope_key:
        values["project"], values["period"] = row.scope_key.split("|", 1)
    if row.dimension == "C" and row.value == -3:
        values["restricted_action"] = row.scope_key
    fields = _fields(eng, row.dimension, row.value)
    return Edit(id=row.id, dimension=row.dimension, value=row.value, quote=row.quote, role=row.speaker_role,
                speaker=row.speaker, action=row.action_label if row.dimension == "M" else "",
                elements={k: str(values[k]) for k in fields if values.get(k)},
                fact_date=row.fact_date, reported=bool(claim.get("reported")), covers=row.covers or [],
                corrects=row.corrects)


def _read(session: Session, vid: int):
    visit = session.get(CustomerVisit, vid)
    customer = session.get(Customer, visit.customer_id) if visit else None
    if not visit or not customer:
        raise LookupError("拜访记录不存在，请刷新客户明细")
    eng = qual.engine(session)
    rows = {r.id: r for r in session.exec(select(QualEvidence).where(
        QualEvidence.visit_id == vid, QualEvidence.customer_id == customer.id,
        QualEvidence.kind == "dim", QualEvidence.status == QualEvidenceStatus.ACTIVE,
    ).order_by(QualEvidence.id))}
    options = _options(eng, customer)
    # 台账单条撤回也会令旧编辑页失效。后台抽取开始、结束或重新排队均要检测。
    token = [vid, customer.id, customer.segment_id, visit.created_at, visit.last_contact, visit.source,
             visit.known_signal, visit.extract_seq, visit.extract_state, qual.rules_digest(eng), options,
             [(row.id, row.version, row.value) for row in rows.values()]]
    revision = hashlib.sha256(json.dumps(token, default=str).encode()).hexdigest()
    return visit, customer, eng, rows, options, revision


def editor(session: Session, vid: int) -> dict:
    visit, customer, eng, rows, options, revision = _read(session, vid)
    dimensions = []
    for dim, spec in eng.dims.items():
        levels = []
        for value in range(spec.min, spec.max + 1):
            if str(value) in spec.levels:
                fields = {key: element_label(key) for key in _fields(eng, dim, value)}
                levels.append({"value": value, "label": spec.label(value), "fields": fields})
        dimensions.append({"id": dim, "name": spec.name, "levels": levels})
    channel, reported = eng.source_channel(visit.source)
    superseded = qual.superseded_map(qual.assess(session)) if rows else {}
    entries = []
    for row in rows.values():
        view = qual.evidence_view(row, eng.cfg, superseded)
        entries.append({"edit": _prefill(eng, row, visit, customer), "origin": row.origin,
                        "status": view["status"], "valid_until": row.valid_until, "scope": view["scope_label"]})
    return {"visit_id": vid, "customer_id": customer.id, "name": customer.name, "revision": revision,
            "last_contact": visit.last_contact, "known_signal": visit.known_signal, "source": visit.source,
            "grade": "二手" if reported else "一手书面" if channel == "written" else "一手口头",
            "extract_state": visit.extract_state, "roles": list(eng.roles), "dimensions": dimensions,
            "entries": entries, **options}


def _claim(eng: Engine, note: Note, edit: Edit, options: dict) -> Claim:
    dim, value, quote = edit.dimension, edit.value, edit.quote
    spec = eng.dims.get(dim)
    if not spec:
        raise ValueError("维度不存在")
    if not spec.min <= value <= spec.max or str(value) not in spec.levels:
        raise ValueError(f"{spec.name}没有 {value} 级")
    if not value:
        raise ValueError("未知不新增证据，请用清除移除原判定")
    if not quote or quote not in note.text:
        raise ValueError("依据须摘自本次拜访原文中的连续文字")
    if edit.role not in note.text or edit.speaker not in note.text:
        raise ValueError("说话人及职务必须出现在本次拜访原文中")
    if edit.corrects and not any(word in quote for word in eng.val["correction_terms"]):
        raise ValueError("标为更正时，引文须包含明确的更正用语")
    named_members = set(options["members"]) & set(eng.cfg.customer_ids_in(quote))
    if edit.covers and (dim != "A" or value < 2 or not set(edit.covers) <= named_members):
        raise ValueError("仅总部的明确授权可覆盖引文中写明的所属门店")
    if dim == "M":
        if edit.action not in options["actions"]:
            raise ValueError("请选择适用于本客户的关联动作")
        if not any(t in quote for t in eng.m_spec(edit.action).get("quote_terms", [edit.action])):
            raise ValueError("引文不支持所选的关联动作")
    elif edit.action:
        raise ValueError("仅下一步承诺可填写关联动作")
    elements: dict[str, str | bool] = {k: v for k, v in edit.elements.items() if v}
    fields = _fields(eng, dim, value)
    if elements.keys() - set(fields):
        raise ValueError("填写了不属于当前维度和等级的要素")
    if dim == "P" and value == 1:
        if not elements:
            raise ValueError("请填写采购归口部门或审批人")
    else:
        for key in fields:
            if key not in elements:
                raise ValueError(f"请填写{element_label(key)}")
    for key, text in edit.elements.items():
        if key == "restricted_action":
            if text not in options["catalog"]:
                raise ValueError("请选择适用于本客户的受限行动")
        elif key not in ("date", "end_date") and text not in quote:
            raise ValueError(f"{element_label(key)}须摘自本条引文")
        if key in ("project", "period") and "|" in text:
            raise ValueError("项目和预算周期不能包含竖线")
    if dim == "K" and value > 0 and any(term in quote for term in ("引荐", "联系人")):
        elements["referral"] = True
    for key in eng.elements_for(dim, value):
        if key in eng.val["affirmation_vocab"]:
            elements[key] = True  # 由 validate 对引文逐词检查肯定和否定用语
    return Claim(dim=dim, value=value, quote=quote, subject=note.customer_id, action=edit.action or None,
                 elements=elements, role=edit.role, speaker=edit.speaker, reported=edit.reported,
                 fact_date=edit.fact_date or note.date, covers=edit.covers, corrects=edit.corrects,
                 tense=eng.val["tense"].get(f"{dim}:{value}", ""),
                 polarity="negate" if value < 0 else "affirm")


def save(session: Session, vid: int, data: Revision) -> dict:
    visit, customer, eng, rows, options, revision = _read(session, vid)
    if data.revision != revision:
        raise Conflict("拜访或证据已更新，请重新打开手动抽取，核对最新结果后再保存")
    ids = [*data.remove_ids, *(e.id for e in data.changes if e.id is not None)]
    if len(ids) != len(set(ids)) or not set(ids) <= rows.keys():
        raise ValueError("证据重复、已撤回或不属于本次拜访")
    if data.changes and (not visit.last_contact or not visit.known_signal.strip() or not visit.source.strip()):
        raise ValueError("请先在客户明细填写最近接触日期、已知信号和证据来源")
    channel, reported = eng.source_channel(visit.source)
    note = Note("", customer.id, visit.source, visit.last_contact, visit.known_signal, channel=channel,
                reported=reported, segment_id=customer.segment_id)
    changed = [edit for edit in data.changes if edit.id is None or
               edit != _prefill(eng, rows[edit.id], visit, customer)]
    replacing = set(data.remove_ids) | {e.id for e in changed}
    occupied = {(r.dimension, r.scope_key) for r in rows.values() if r.id not in replacing}
    edits = []
    for edit in changed:
        previous = rows.get(edit.id)
        if previous and previous.dimension != edit.dimension:
            raise ValueError("维度与原证据不符，请清除原判定后另行补录")
        try:
            claim = _claim(eng, note, edit, options)
        except ValueError as exc:
            spec = eng.dims.get(edit.dimension)
            raise ValueError(f"{spec.name if spec else '手动抽取'}：{exc}") from exc
        scope = eng.claim_key(claim, customer.segment_id)
        if (claim.dim, scope) in occupied:
            raise ValueError(f"{eng.dims[claim.dim].name}已有相同范围的判定，请直接修改原记录")
        occupied.add((claim.dim, scope))
        edits.append((previous, claim, ("dim", claim.dim, scope)))
    if not edits and not data.remove_ids:
        raise ValueError("没有需要保存的改动")

    if edits:
        raw = RawNote(source_type=note.source, source_date=note.date, text=note.text)
        session.add(raw)
        session.flush()
        for previous, claim, key in edits:
            note.id = f"manual:{raw.id}:{claim.dim}:{key[2]}"
            new, = qual.write_note(session, eng, note, [[claim]], origin="manual", raw_id=raw.id,
                                   visit_id=vid, parents={key: previous})
            if previous:
                previous.status = QualEvidenceStatus.WITHDRAWN
                previous.status_note = f"手动抽取修订，见证据 #{new.id}"
    for eid in data.remove_ids:
        rows[eid].status = QualEvidenceStatus.WITHDRAWN
        rows[eid].status_note = "手动抽取清除"
    visit.extract_seq = (visit.extract_seq or 0) + 1
    visit.extract_state, visit.extract_error = "done", ""
    session.flush()
    qual.recompute(session, "客户明细手动抽取")
    return {"visit_id": vid, "saved": len(edits), "removed": len(data.remove_ids)}
