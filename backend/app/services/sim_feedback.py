"""模拟反馈（演示用）：在行动清单逐条或按方案批量生成，走与真实反馈同一写入路径（work_items.add_feedback），带模拟标记。

流程：start（登记批次、先跳过不该生成的）→ 写锁外读输入、调模型或模板 → 写锁内重新核对后写入 → 后台抽取（同真实反馈）。
- 跳过并报告：已关闭（已替换、已取消）、已有人工反馈、已有模拟反馈（重复请求）、正在别的批次里生成。
- 日期由系统定，限制在行动的时间窗内（方案为分析日到截止日；核实为派出日到期限）；模型只拿截至模拟日的同客历史。
- 清理：先预览，再按批次（或全部）撤回模拟证据、删除模拟拜访和它记的触达，同步客户最新一行并重算；
  已存方案、花费和历史快照不改；会连客户一起删的那条跳过并说明；真实反馈不动。
- 重置会删掉在途批次：写回前发现批次不在了就放弃，不回写旧数据。
"""

from __future__ import annotations

import logging
from datetime import date, timedelta

from sqlmodel import Session, select

from ..db import get_engine
from ..models import (
    ContactLog, Customer, CustomerVisit, PlanAnalysis, QualEvidence, SimBatch, VerificationTask, WorkItem, now,
)
from . import work_items

logger = logging.getLogger(__name__)

CLEARED = "模拟反馈已清理"


class SimError(ValueError):
    pass


def start(session: Session, item_ids: list[int] | None = None, analysis_id: int | None = None) -> tuple[SimBatch, bool]:
    """返回批次和是否需要调度生成。重复请求复用在途批次，全部跳过时只返回说明，不落空批次。"""
    if analysis_id is not None:
        plan = session.get(PlanAnalysis, analysis_id)
        if plan is None:
            raise LookupError("方案不存在")
        if plan.status != "effective":
            raise SimError("只有生效方案下发了行动，试算、诊断和已替换的方案不能模拟反馈")
        items = list(session.exec(select(WorkItem).where(WorkItem.analysis_id == analysis_id).order_by(WorkItem.id)).all())
    else:
        ids = [int(i) for i in (item_ids or [])]
        if not ids:
            raise SimError("请选择要模拟反馈的行动")
        items = [w for i in dict.fromkeys(ids) if (w := session.get(WorkItem, i)) is not None]
        if not items:
            raise LookupError("行动不存在")
    busy = {i: b for b in session.exec(select(SimBatch).where(SimBatch.state == "running")).all()
            for i in (b.item_ids or [])}
    fb = work_items.feedback_of(session, [w.id for w in items])
    todo, skipped = [], []
    for w in items:
        visits = fb.get(w.id, [])
        reason = ""
        if w.inactive_reason:
            reason = "方案已被替换" if w.inactive_reason == "replaced" else "已取消"
        elif any(not v.is_simulated for v in visits):
            reason = "已有人工反馈"
        elif visits:
            reason = "已有模拟反馈（重复请求）"
        elif w.id in busy:
            reason = "正在另一批里生成"
        if reason:
            skipped.append({"item_id": w.id, "customer_id": w.customer_id, "action_id": w.action_id, "reason": reason})
        else:
            todo.append(w.id)
    if not todo:
        running = {busy[w.id].id: busy[w.id] for w in items if w.id in busy}
        if len(running) == 1:
            return next(iter(running.values())), False
        return SimBatch(analysis_id=analysis_id, skipped=skipped, state="done", finished_at=now()), False
    batch = SimBatch(analysis_id=analysis_id, item_ids=todo, skipped=skipped)
    session.add(batch)
    session.commit()
    session.refresh(batch)
    return batch, True


def sim_day(w: WorkItem, index: int, total: int) -> date:
    """模拟日：方案动作按行动在批次里的顺序分散在时间窗中段，核实任务派出后第 3 天；都不超过截止日、不早于开始日。"""
    start = w.start_date or date.today()
    end = w.due_date or (start + timedelta(days=7))
    span = max((end - start).days, 0)
    if w.kind == "plan":
        offset = min(span, 7 + (index * max(span - 10, 1)) // max(total, 1))
    else:
        offset = min(span, 3)
    return start + timedelta(days=offset)


def inputs(batch_id: int) -> list[dict] | None:
    """写锁外读出生成要用的内容；批次已不在（被重置）或不在生成中时返回 None。"""
    from . import analysis as svc

    with Session(get_engine()) as session:
        batch = session.get(SimBatch, batch_id)
        if batch is None or batch.state != "running":
            return None
        items = [w for i in batch.item_ids if (w := session.get(WorkItem, i)) is not None]
        specs = []
        for k, w in enumerate(items):
            c = session.get(Customer, w.customer_id)
            if c is None:
                continue
            day = sim_day(w, k, len(items))
            history = [v.known_signal for v in session.exec(
                select(CustomerVisit).where(CustomerVisit.customer_id == w.customer_id, CustomerVisit.last_contact <= day)
                .order_by(CustomerVisit.last_contact, CustomerVisit.id)).all() if v.known_signal]
            score = 0.0
            if w.analysis_id:
                plan = session.get(PlanAnalysis, w.analysis_id)
                it = next((x for x in svc.items_with_info(plan.result, plan.snapshot)
                           if x["customer_id"] == w.customer_id and x["action_id"] == w.action_id), None) if plan else None
                score = float((it or {}).get("score", 0))
            task = session.get(VerificationTask, w.task_id) if w.task_id else None
            specs.append({"item_id": w.id, "kind": w.kind, "customer_id": w.customer_id, "customer_name": c.name,
                          "segment_id": c.segment_id, "action_id": w.action_id, "score": score,
                          "question": task.question if task else w.purpose, "date": day.isoformat(),
                          "follow_date": ((w.due_date or day) + timedelta(days=7)).isoformat(), "history": history})
        return specs


def write(batch_id: int, specs: list[dict], rows: list[dict], generator: str) -> list[tuple[int, int]]:
    """写锁内写回：批次不在了（重置）就放弃；逐条重新核对行动仍可反馈，走真实反馈同一路径写入并打模拟标记。返回待抽取。"""
    from . import visits as visit_svc

    by_spec = {s["item_id"]: s for s in specs}
    jobs: list[tuple[int, int]] = []
    with Session(get_engine()) as session:
        batch = session.get(SimBatch, batch_id)
        if batch is None or batch.state != "running":
            return []
        skipped, written = list(batch.skipped or []), []
        for r in rows:
            s = by_spec.get(r["item_id"])
            w = session.get(WorkItem, r["item_id"]) if s else None
            if w is None:
                continue
            if w.inactive_reason or work_items.has_feedback(session, w.id):
                skipped.append({"item_id": w.id, "customer_id": w.customer_id, "action_id": w.action_id,
                                "reason": "生成期间行动已关闭或已有反馈"})
                continue
            try:
                visit, new, created = work_items.add_feedback(session, w.id, {
                    "last_contact": s["date"], "source": "访谈记录", "known_signal": r["known_signal"],
                    "status": r["status"], "pending_item": r["pending_item"],
                    "note": f"模拟反馈（批次 #{batch_id}，{'AI 生成' if generator == 'ai' else '规则模板'}）",
                    "request_key": f"sim:{batch_id}:{w.id}"})
            except (work_items.FeedbackError, visit_svc.VisitError, ValueError) as e:
                skipped.append({"item_id": w.id, "customer_id": w.customer_id, "action_id": w.action_id, "reason": str(e)})
                continue
            visit.is_simulated, visit.sim_batch_id, visit.sim_generator = True, batch_id, generator
            session.add(visit)
            written.append(visit.id)
            jobs += new
        batch.skipped, batch.visit_ids, batch.written = skipped, written, len(written)
        batch.generator, batch.state, batch.finished_at = generator, "done", now()
        session.add(batch)
        session.flush()
        if written:
            visit_svc.regrade(session, "模拟反馈")
        session.commit()
    return jobs


def fail(batch_id: int, error: str) -> None:
    with Session(get_engine()) as session:
        batch = session.get(SimBatch, batch_id)
        if batch is None or batch.state != "running":
            return
        batch.state, batch.error, batch.finished_at = "failed", error, now()
        session.add(batch)
        session.commit()


async def run(lock, batch_id: int) -> None:
    """后台执行一批：读输入、生成都在写锁外；写回与其他写请求串行；随后照常抽取。"""
    import asyncio

    from .visits import run_jobs

    try:
        specs = await asyncio.to_thread(inputs, batch_id)
        if not specs:
            return
        from ..ai import simulate

        rows, generator = await asyncio.to_thread(simulate.generate, specs)
        async with lock:
            jobs = await asyncio.to_thread(write, batch_id, specs, rows, generator)
    except Exception:  # noqa: BLE001
        logger.exception("模拟反馈批次 %s 失败", batch_id)
        async with lock:
            await asyncio.to_thread(fail, batch_id, "生成失败，可以再试一次")
        return
    if jobs:
        await run_jobs(lock, jobs)


def progress(session: Session, batch: SimBatch) -> dict:
    visits = [v for i in (batch.visit_ids or []) if (v := session.get(CustomerVisit, i)) is not None]
    extracting = sum(1 for v in visits if v.extract_state in ("none", "running"))
    failed = sum(1 for v in visits if v.extract_state == "failed")
    return {**batch.model_dump(mode="json"),
            "latest_visit": max((v.last_contact for v in visits if v.last_contact), default=None),
            "total": len(batch.item_ids or []), "extracting": extracting,
            "extract_failed": failed, "extracted": len(visits) - extracting - failed,
            "state_text": {"running": "生成中", "done": ("没有生成，全部跳过" if not batch.written
                                                       else "已写入，抽取中" if extracting else "已写入"),
                           "failed": "生成失败", "cleared": "已清理"}.get(batch.state, batch.state)}


# ---------- 清理 ----------


def _targets(session: Session, batch_id: int | None) -> list[CustomerVisit]:
    q = select(CustomerVisit).where(CustomerVisit.is_simulated == True)  # noqa: E712
    if batch_id is not None:
        q = q.where(CustomerVisit.sim_batch_id == batch_id)
    return list(session.exec(q.order_by(CustomerVisit.id)).all())


def _contacts(session: Session, vid: int) -> list[ContactLog]:
    return list(session.exec(select(ContactLog).where(ContactLog.note == f"行动反馈（拜访 #{vid}）")).all())


def cleanup(session: Session, batch_id: int | None = None, *, preview: bool = True) -> dict:
    """先预览再清理：按批次（不给即全部）撤回模拟证据、删除模拟拜访及它记的触达，同步客户最新一行并重算。
    已存方案、花费和历史快照不改（标明分析曾含模拟）；真实反馈不动；会连客户一起删的跳过并说明。"""
    from . import visits as visit_svc

    rows, skipped = [], []
    count = {}
    for v in _targets(session, batch_id):
        n = count.setdefault(v.customer_id, len(visit_svc.visits_of(session, v.customer_id)))
        if n <= 1:
            skipped.append({"visit_id": v.id, "customer_id": v.customer_id, "reason": "这是这家客户仅剩的一条拜访，删掉会连客户一起删，未清理"})
            continue
        count[v.customer_id] = n - 1
        evidence = session.exec(select(QualEvidence.id).where(QualEvidence.visit_id == v.id)).all()
        rows.append({"visit_id": v.id, "customer_id": v.customer_id, "work_item_id": v.work_item_id,
                     "batch_id": v.sim_batch_id, "last_contact": v.last_contact, "known_signal": v.known_signal,
                     "evidence": len(evidence), "contacts": len(_contacts(session, v.id))})
    analyses = sorted({a.id for a in session.exec(select(PlanAnalysis)).all()
                       if set((a.snapshot or {}).get("cutoff", {}).get("visit_ids", [])) & {r["visit_id"] for r in rows}})
    out = {"batch_id": batch_id, "visits": len(rows), "evidence": sum(r["evidence"] for r in rows),
           "contacts": sum(r["contacts"] for r in rows), "rows": rows, "skipped": skipped,
           "analyses_with_simulation": analyses}
    if preview:
        return out
    customers = set()
    for r in rows:
        v = session.get(CustomerVisit, r["visit_id"])
        visit_svc.withdraw_visit(session, v.id, CLEARED)
        for c in _contacts(session, v.id):
            session.delete(c)
        customers.add(v.customer_id)
        session.delete(v)
    session.flush()
    for cid in customers:
        visit_svc.sync_customer(session, cid)
    q = select(SimBatch) if batch_id is None else select(SimBatch).where(SimBatch.id == batch_id)
    for b in session.exec(q).all():
        if b.state in ("done", "failed"):
            b.state = "cleared"
            session.add(b)
    session.flush()
    if rows:
        visit_svc.regrade(session, "清理模拟反馈")
    return out
