"""方案版本与资源账。

- 草案：从场景或已批准版本派生，保存求解输入、配置和结果的快照；
- 审批发布：写审批理由，快照从此不可变；批准时同步资源账（新增预留、释放被撤下的预留）；
- 重算：在已批准版本上按当前证据与资源账重算，先扣除资源账中已锁定和已发生的分配，只重排可释放的预留，
  生成新草案，原批准版本保留。
"""

from __future__ import annotations

import hashlib
import json
from copy import deepcopy
from dataclasses import asdict
from datetime import date, timedelta
from typing import Any

from sqlmodel import Session, select

from ..models import LedgerEntry, LedgerState, PlanVersion, Scenario, VersionStatus, now
from ..solver.engine import SolveInput, compare, solve
from .planning import build_input
from . import qualification as qual

LEDGER_KEYS = ("fixed_items", "offsets")


class StaleInputError(ValueError):
    pass


def snapshot_input(inp: SolveInput) -> dict[str, Any]:
    d = asdict(inp)
    d["pair_values"] = {f"{a}|{c}": v for (a, c), v in d["pair_values"].items()}
    d["offsets"] = [[p, r, v] for (p, r), v in d["offsets"].items()]
    return json.loads(json.dumps(d, ensure_ascii=False, default=str))


def _hash(data: dict) -> str:
    return hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def current_approved(session: Session) -> PlanVersion | None:
    rows = session.exec(select(PlanVersion).where(PlanVersion.status == VersionStatus.APPROVED)).all()
    return max(rows, key=lambda v: (v.approved_at, v.id)) if rows else None


def live_entries(session: Session) -> list[LedgerEntry]:
    cur = current_approved(session)
    if cur is None:
        return []
    return list(session.exec(
        select(LedgerEntry).where(LedgerEntry.version_id == cur.id, LedgerEntry.state != LedgerState.RELEASED)
    ).all())


def ledger_overrides(session: Session) -> dict:
    """已锁定 / 已发生的分配必须保留；实际与计划的差额、解约费计为固定占用。"""
    fixed, offsets = [], {}
    for e in live_entries(session):
        if e.state in (LedgerState.LOCKED, LedgerState.ACTUAL):
            fixed.append([e.action_id, e.customer_id, e.period])
        if e.state == LedgerState.ACTUAL:
            for rid in set(e.actual) | set(e.planned):
                delta = float(e.actual.get(rid, 0)) - float(e.planned.get(rid, 0))
                if delta:
                    offsets[(e.period, rid)] = offsets.get((e.period, rid), 0) + delta
    for e in session.exec(select(LedgerEntry)).all():
        for rid, amount in (e.fee or {}).items():
            offsets[(e.period, rid)] = offsets.get((e.period, rid), 0) + float(amount)
    out = {}
    if fixed:
        out["fixed_items"] = sorted(fixed)
    if offsets:
        out["offsets"] = [[p, r, round(v, 4)] for (p, r), v in sorted(offsets.items())]
    return out


def _with_ledger(session: Session, overrides: dict) -> dict:
    ov = {k: v for k, v in deepcopy(overrides or {}).items() if k not in LEDGER_KEYS}
    ov.update(ledger_overrides(session))
    return ov


def make_version(
    session: Session, name: str, overrides: dict, *, parent_id: int | None = None, scenario_id: int | None = None,
    events: list | None = None, note: str = "", conflicts: list | None = None, created_by: str = "user",
    commit: bool = True,
) -> PlanVersion:
    inp = build_input(session, overrides)
    snap = snapshot_input(inp)
    qualification = qualification_input(session)
    v = PlanVersion(
        name=name,
        parent_id=parent_id,
        scenario_id=scenario_id,
        overrides=overrides,
        inputs=snap,
        inputs_hash=_hash({"inputs": snap, "qualification": qualification}),
        allocation={},  # 分配配置已下线；旧版本里存着的快照照原样保留
        qualification=qualification,
        result=solve(inp),
        events=events or [],
        change_note=note,
        conflicts=conflicts or [],
        created_by=created_by,
    )
    session.add(v)
    if commit:
        session.commit()
        session.refresh(v)
    else:
        session.flush()
    return v


def from_scenario(session: Session, scenario_id: int, name: str | None = None) -> PlanVersion:
    sc = session.get(Scenario, scenario_id)
    if sc is None:
        raise ValueError("场景不存在")
    cur = current_approved(session)
    return make_version(
        session, name or sc.name, _with_ledger(session, sc.overrides), parent_id=cur.id if cur else None,
        scenario_id=sc.id, note=f"由场景「{sc.name}」生成",
    )


def is_stale(session: Session, v: PlanVersion) -> bool:
    """输入（基础数据、证据、配置、资源账）自生成草案后是否变化。"""
    ov = _with_ledger(session, v.overrides)
    snap = snapshot_input(build_input(session, ov))
    qualification = qualification_input(session)
    return _hash({"inputs": snap, "qualification": qualification}) != v.inputs_hash


def qualification_input(session: Session) -> dict:
    a = qual.assess(session)
    out = {"as_of": a.ctx.as_of.isoformat(), "evidence_ids": [r.id for r in a.evidence],
           "rules": a.eng.cfg.model_dump(mode="json")}
    terminations = qual.termination_proposals(a)
    if terminations:  # 建议解约随方案版本交审批；没有时不加这一项，原有草案的输入摘要不变
        out["terminations"] = terminations
    return out


def approve(session: Session, vid: int, reason: str, approver: str) -> PlanVersion:
    v = session.get(PlanVersion, vid)
    if v is None:
        raise ValueError("版本不存在")
    if v.status != VersionStatus.DRAFT:
        raise ValueError("只有草案可以审批，已批准版本不可修改")
    if not reason.strip():
        raise ValueError("请填写审批理由")
    if not v.result.get("feasible"):
        raise ValueError("不可行的方案不能发布")
    if is_stale(session, v):
        raise StaleInputError("草案生成后输入已变化（证据、基础数据、配置或资源账），请重算后再审批")
    prev = current_approved(session)
    assessment = qual.assess(session) if v.qualification else None
    terminations = (v.qualification or {}).get("terminations", [])
    if terminations:
        _check_termination_approver(session, approver)
    v.status = VersionStatus.APPROVED
    v.approval_reason = reason.strip()
    v.approved_by = approver.strip()
    v.approved_at = now()
    session.add(v)
    _sync_ledger(session, v, prev, assessment)
    terminated = _execute_terminations(session, v, terminations, assessment) if terminations else []
    qual.recompute(session, "方案审批")
    if terminated:
        session.flush()
        if not session.exec(select(PlanVersion).where(PlanVersion.parent_id == v.id,
                                                      PlanVersion.status == VersionStatus.DRAFT)).first():
            pending_replan(session, v, "建议解约已执行，释放的资源重新分配")
    session.commit()
    session.refresh(v)
    return v


def _check_termination_approver(session: Session, approver: str) -> None:
    approvers = qual.commitment_policy()["approvers"]
    if approvers and approver.strip() not in approvers:
        raise ValueError(f"该方案含建议解约，需由 {'/'.join(approvers)} 审批")


def _execute_terminations(session: Session, v: PlanVersion, terminations: list[dict],
                          assessment: qual.Assessment | None) -> list[LedgerEntry]:
    """批准包含建议解约的方案版本时执行解约：锁定改为解约（留档），占用退回资源账，解约费计入已花费用。

    只执行审批时仍然成立的建议（锁定仍在、拒绝仍有效）；拒绝已解除的自动撤回，锁定照旧。
    """
    current = {p["ledger_id"]: p for p in qual.termination_proposals(assessment)} if assessment else {}
    done = []
    for p in terminations:
        e = session.get(LedgerEntry, p["ledger_id"])
        if e is None or e.state != LedgerState.LOCKED or p["ledger_id"] not in current:
            continue
        fee = current[p["ledger_id"]]["fee"]
        merged = dict(e.fee or {})
        for k, amount in fee.items():
            merged[k] = round(float(merged.get(k, 0)) + amount, 4)
        e.fee = merged
        e.state, e.release_code, e.released_by = LedgerState.RELEASED, "TERMINATED", v.id
        e.note = (f"{v.approved_by or '审批人'} 批准方案 #{v.id}，执行建议解约："
                  f"客户 {qual.day_text(date.fromisoformat(p['refused_on']))}明确拒绝"
                  + (f"（证据 #{p['evidence_id']}）" if p.get("evidence_id") else "")
                  + f"，计解约费 {current[p['ledger_id']]['fee_text']}")
        e.updated_at = now()
        session.add(e)
        done.append(e)
    return done


def _sync_ledger(session: Session, v: PlanVersion, prev: PlanVersion | None,
                 assessment: qual.Assessment | None = None) -> None:
    entries = {}
    if prev is not None:
        for e in session.exec(
            select(LedgerEntry).where(LedgerEntry.version_id == prev.id, LedgerEntry.state != LedgerState.RELEASED)
        ).all():
            entries[(e.action_id, e.customer_id, e.period)] = e
    for it in v.result.get("items", []):
        key = (it["action_id"], it["customer_id"], it["period"])
        e = entries.pop(key, None)
        if (assessment and e and e.state == LedgerState.RESERVED and e.reserved_until
                and e.reserved_until <= assessment.ctx.as_of):
            e.state, e.release_code, e.released_by = LedgerState.RELEASED, "EXPIRED", v.id
            e.updated_at = now()
            session.add(e)
            e = None
        if e is None:
            e = LedgerEntry(version_id=v.id, origin_version_id=v.id, action_id=key[0], customer_id=key[1],
                            period=key[2], planned=it.get("consumption", {}))
        if assessment and e.state == LedgerState.RESERVED and e.reserved_at is None:
            e.reserved_at = assessment.ctx.as_of
            e.reserved_until = e.reserved_at + timedelta(days=assessment.eng.cfg.setting("reserve_days", 7))
            e.basis = qual.reservation_basis(assessment, e.action_id, e.customer_id)
        if e.state == LedgerState.RESERVED:
            e.planned = it.get("consumption", {})
        e.version_id = v.id
        e.updated_at = now()
        session.add(e)
    for e in entries.values():
        if e.state == LedgerState.RESERVED:
            e.state = LedgerState.RELEASED
            e.released_by = v.id
            e.release_code = "RECALC"
        else:  # 锁定 / 已发生的分配不会被重排掉；保险起见仍挂到新版本
            e.version_id = v.id
        e.updated_at = now()
        session.add(e)


def recalc(session: Session, vid: int, note: str = "", created_by: str = "user") -> PlanVersion:
    """按当前证据与资源账在已批准版本上派生新草案，不覆盖原版本。信号变化在证据台账登记。"""
    parent = session.get(PlanVersion, vid)
    if parent is None:
        raise ValueError("版本不存在")
    if parent.status != VersionStatus.APPROVED:
        raise ValueError("只能从已批准版本重算")
    ov = _with_ledger(session, parent.overrides)
    return make_version(
        session, f"{parent.name}·重算", ov, parent_id=parent.id, scenario_id=parent.scenario_id,
        note=note or "按当前证据和资源账重算", created_by=created_by,
    )


def version_diff(session: Session, a: PlanVersion, b: PlanVersion) -> dict:
    diff = compare(a.result, b.result)
    states = {(e.action_id, e.customer_id, e.period): e.state.value if hasattr(e.state, "value") else e.state
              for e in session.exec(select(LedgerEntry).where(LedgerEntry.version_id == a.id)).all()}
    released, totals = [], {}
    for it in diff["removed"]:
        state = states.get((it["action_id"], it["customer_id"], it["period"]), "RESERVED")
        it["ledger_state"] = state
        if state in ("RESERVED", "RELEASED"):
            released.append(it)
            if it["period"] == "FIRST":
                for rid, amount in it.get("consumption", {}).items():
                    totals[rid] = round(totals.get(rid, 0) + amount, 2)
    diff["released"] = released
    diff["released_first"] = totals
    return diff


def update_entry(session: Session, eid: int, state: str, actual: dict | None = None, approver: str = "",
                 note: str = "", completed_date: date | None = None) -> LedgerEntry:
    e = session.get(LedgerEntry, eid)
    if e is None:
        raise ValueError("资源账记录不存在")
    cur = current_approved(session)
    if cur is None or e.version_id != cur.id or e.state == LedgerState.RELEASED:
        raise ValueError("只能登记当前批准版本中的有效分配")
    old, new = LedgerState(e.state), LedgerState(state)
    qualification = qual.assess(session)
    allowed = {
        (LedgerState.RESERVED, LedgerState.LOCKED),
        (LedgerState.RESERVED, LedgerState.ACTUAL),
        (LedgerState.LOCKED, LedgerState.ACTUAL),
        (LedgerState.LOCKED, LedgerState.RESERVED),
        (LedgerState.ACTUAL, LedgerState.ACTUAL),
    }
    if (old, new) not in allowed:
        if not (new == LedgerState.RELEASED and old in (LedgerState.RESERVED, LedgerState.LOCKED)):
            raise ValueError(f"不支持从 {old.value} 改为 {new.value}")
    day = qualification.ctx.as_of
    if new == LedgerState.LOCKED:
        decision = qualification.decisions.get(e.customer_id)
        if not e.reserved_until or e.reserved_until <= day or not decision or e.action_id not in decision.lockable:
            raise ValueError("锁定需要有效预留、已审批方案、当前锁定关卡和双方确认的未来日期")
        e.agreed_date = qualification.states[e.customer_id].m_agreed[e.action_id]
    elif new == LedgerState.ACTUAL and old != LedgerState.ACTUAL:
        completed_date = completed_date or day
        if old != LedgerState.LOCKED or e.agreed_date is None or not e.agreed_date <= completed_date <= day:
            raise ValueError("请在约定日后为已锁定的承诺登记执行结果")
        if (day - e.agreed_date).days > qualification.eng.cfg.setting("m2_backfill_days", 3):
            raise ValueError("已过执行结果补录期，请按合同处理原承诺")
        e.completed_date = completed_date
    elif new == LedgerState.RESERVED and old == LedgerState.LOCKED:
        new = LedgerState.RELEASED
    if new == LedgerState.RELEASED:
        e.release_code, e.released_by = "CANCELLED", cur.id
    if old == LedgerState.LOCKED and new in (LedgerState.RESERVED, LedgerState.RELEASED):
        policy = qual.commitment_policy()  # rules.yaml 的 commitments（题目没给，是我们补的假设）
        if policy["approvers"] and approver not in policy["approvers"]:
            raise ValueError(f"解除锁定需由 {'/'.join(policy['approvers'])} 审批")
        if e.period not in policy["periods"]:
            raise ValueError("该阶段的承诺不可撤")
        fee = policy["fee"]
        merged = dict(e.fee or {})
        for k, v in fee.items():
            merged[k] = round(float(merged.get(k, 0)) + v, 4)
        e.fee = merged
        note = note or f"{approver} 批准解锁" + (f"，计解约费 {fee}" if fee else "")
    if new == LedgerState.ACTUAL:
        e.actual = {k: float(v) for k, v in (actual or e.actual or e.planned).items()}
    e.state = new
    if note:
        e.note = note
    e.updated_at = now()
    session.add(e)
    session.flush()
    qual.recompute(session, "资源账变更")
    if new == LedgerState.RELEASED:
        pending_replan(session, cur, "资源账取消后重算")
    session.commit()
    session.refresh(e)
    return e


def pending_replan(session: Session, parent: PlanVersion, reason: str) -> PlanVersion:
    return make_version(session, f"{parent.name}·重算", _with_ledger(session, parent.overrides),
                        parent_id=parent.id, scenario_id=parent.scenario_id, note=reason,
                        created_by="system", commit=False)
