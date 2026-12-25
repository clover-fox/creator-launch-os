"""客群权重：排方案时，客户得分 = 八个维度等级直接相加（原始分）× 客户所在客群的权重。

- 只用在排方案（求解器的客户得分、配对得分，含试算场景）；分级等级、过关条件、主行动、核实任务排序都不乘权重。
- 没有配置的客群按 1.0；新增客群自动出现，默认 1.0。权重 > 0，乘完正负号不变，资格判断（得分 > 0 等）不受影响。
- 每次保存留一条修改记录（时间、哪些客群从多少到多少），可恢复上一版。已批准的方案是不可变快照，不重算。
"""

from __future__ import annotations

from sqlmodel import Session, select

from ..models import Scenario, Segment, SegmentWeight, SegmentWeightLog, now

DEFAULT = 1.0
MIN, MAX = 0.1, 5.0


class WeightError(ValueError):
    pass


def segments(session: Session) -> list[Segment]:
    return list(session.exec(select(Segment).order_by(Segment.id)).all())


def weights(session: Session) -> dict[str, float]:
    """每个客群的权重；客群表里有、权重表里没有的按 1.0。"""
    saved = {w.segment_id: w.weight for w in session.exec(select(SegmentWeight)).all()}
    return {s.id: float(saved.get(s.id, DEFAULT)) for s in segments(session)}


def weight_of(table: dict[str, float], segment_id: str) -> float:
    return float(table.get(segment_id, DEFAULT))


def apply(raw: float, weight: float) -> float:
    """乘过权重的得分，保留三位小数；权重为 1.0 时与原始分完全相同。"""
    return round(raw * weight, 3) if weight != DEFAULT else raw


def validate(value) -> float:
    try:
        w = float(value)
    except (TypeError, ValueError):
        raise WeightError(f"权重「{value}」不是数字") from None
    if w != w or not (MIN <= w <= MAX):
        raise WeightError(f"权重要在 {MIN:g} 到 {MAX:g} 之间，现在是 {value}")
    if abs(round(w, 1) - w) > 1e-9:
        raise WeightError(f"权重只保留一位小数，现在是 {value}")
    return round(w, 1)


def _write(session: Session, table: dict[str, float], note: str) -> SegmentWeightLog | None:
    before = weights(session)
    names = {s.id: s.name for s in segments(session)}
    after = {**before, **table}
    changes = [{"segment_id": sid, "name": names.get(sid, sid), "old": before[sid], "new": after[sid]}
               for sid in before if after[sid] != before[sid]]
    if not changes:
        return None
    for sid, w in after.items():
        row = session.get(SegmentWeight, sid)
        if row is None:
            row = SegmentWeight(segment_id=sid, weight=w)
        row.weight, row.updated_at = w, now()
        session.add(row)
    log = SegmentWeightLog(changes=changes, before=before, after=after, note=note)
    session.add(log)
    session.flush()
    return log


def save(session: Session, table: dict, note: str = "保存") -> SegmentWeightLog | None:
    """保存一套权重；只改了的客群记进修改记录。没有变化时不留记录，返回 None。"""
    known = {s.id for s in segments(session)}
    unknown = sorted(set(table) - known)
    if unknown:
        raise WeightError(f"没有这个客群：{'、'.join(unknown)}")
    return _write(session, {sid: validate(v) for sid, v in table.items()}, note)


def history(session: Session, limit: int = 50) -> list[SegmentWeightLog]:
    q = select(SegmentWeightLog).order_by(SegmentWeightLog.id.desc()).limit(limit)
    return list(session.exec(q).all())


def restore_previous(session: Session) -> SegmentWeightLog:
    """恢复上一版：把最近一次修改之前的那套权重写回（本身也记一条修改记录）。"""
    last = session.exec(select(SegmentWeightLog).order_by(SegmentWeightLog.id.desc())).first()
    if last is None:
        raise WeightError("还没有修改记录，没有上一版可以恢复")
    known = {s.id for s in segments(session)}
    target = {sid: float(w) for sid, w in (last.before or {}).items() if sid in known}
    log = _write(session, target, f"恢复上一版（撤销 #{last.id} 的修改）")
    if log is None:
        raise WeightError("现在的权重已经和上一版一样")
    return log


def resolve_scenarios(session: Session) -> int:
    """权重变了：已算过的试算场景按新权重立刻重算。已批准的方案是快照，不动。"""
    from .planning import solve_scenario

    count = 0
    for sc in session.exec(select(Scenario)).all():
        if not sc.result:  # 还没算过或已作废的场景，打开时再算
            continue
        solve_scenario(session, sc)
        count += 1
    return count
