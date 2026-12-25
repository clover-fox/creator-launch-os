"""行动清单：方案动作 + 核实任务两类行动，标明来源。

- 方案动作（kind=plan）：只有「生效」的方案分析下发，与方案同一事务；每条唯一键 分析×客户×动作，次数固定 1，
  截止日 = 方案时间窗末日。试算、诊断记录不下发。同一分析日期重跑替换旧方案时，旧方案里还没反馈的行动关闭（已替换），
  已反馈的保留执行事实，不转挂到新方案。
- 核实任务（kind=verify）：按原核实任务 ID 和派发轮次幂等生成，问谁、问题、责任人、期限、优先级取自原任务。
  任务取消 → 未反馈的这一轮关闭；取消后重开 → 新一轮（不继承旧反馈）；反馈抽取完仍缺证据 → 再派一轮跟进。
- 反馈 = 新增一条拜访并关联行动（CustomerVisit.work_item_id）。有反馈即完成，不单独登记完成。
- 资源账不看这里：方案生成即花掉，逾期、删反馈、清模拟都不退资源。
"""

from __future__ import annotations

import re

from collections import defaultdict
from datetime import date, timedelta

from sqlmodel import Session, func, select

from ..models import CustomerVisit, PlanAnalysis, TaskStatus, VerificationTask, WorkItem, now

KIND_TEXT = {"plan": "方案动作", "verify": "核实任务"}
INACTIVE_TEXT = {"replaced": "方案已被替换", "cancelled": "已取消"}
OWNER_BY_CATEGORY = {"EVENT": "销售", "DEEP": "应用团队"}


def plan_uniq(analysis_id: int, customer_id: str, action_id: str) -> str:
    return f"plan:{analysis_id}:{customer_id}:{action_id}"


def verify_uniq(task_id: int, generation: int) -> str:
    return f"verify:{task_id}:{generation}"


def feedback_of(session: Session, ids) -> dict[int, list[CustomerVisit]]:
    """{行动编号: 关联的拜访（按日期、编号排）}。"""
    ids = [i for i in ids if i is not None]
    out: dict[int, list[CustomerVisit]] = defaultdict(list)
    if not ids:
        return out
    for v in session.exec(select(CustomerVisit).where(CustomerVisit.work_item_id.in_(ids))).all():
        out[v.work_item_id].append(v)
    for rows in out.values():
        rows.sort(key=lambda v: (v.last_contact or date.min, v.id or 0))
    return out


def has_feedback(session: Session, item_id: int) -> bool:
    return session.exec(select(CustomerVisit.id).where(CustomerVisit.work_item_id == item_id)).first() is not None


def _category(item: dict) -> str:
    c = item.get("category", "")
    return getattr(c, "value", c) or ""


# ---------- 方案动作 ----------


def dispatch_plan(session: Session, row: PlanAnalysis) -> list[WorkItem]:
    """生效方案下发行动：每个（客户, 动作）一条，已存在的跳过（可重复执行）。不提交，由调用方与方案同一事务提交。"""
    if row.status != "effective" or row.id is None:
        return []
    from . import analysis as svc

    have = {w.uniq for w in session.exec(select(WorkItem).where(WorkItem.analysis_id == row.id)).all()}
    out = []
    for it in svc.items_with_info(row.result, row.snapshot):
        uniq = plan_uniq(row.id, it["customer_id"], it["action_id"])
        if uniq in have:
            continue
        notes = [n for n in it.get("notes") or [] if n]
        item = WorkItem(kind="plan", uniq=uniq, customer_id=it["customer_id"], analysis_id=row.id,
                        action_id=it["action_id"], purpose="；".join(notes) or f"执行{it.get('action_name', it['action_id'])}",
                        target_dims=list(it.get("target_dims") or []), conditions=list(it.get("conditions") or []),
                        owner=OWNER_BY_CATEGORY.get(_category(it), "销售"),
                        start_date=row.as_of, due_date=row.window_end)
        session.add(item)
        out.append(item)
        have.add(uniq)
    session.flush()
    return out


def close_replaced(session: Session, old: PlanAnalysis, by: PlanAnalysis) -> dict:
    """旧方案被替换：还没反馈的行动关闭（已替换）；已反馈的保留执行事实，不转挂。"""
    closed, kept = 0, 0
    items = list(session.exec(select(WorkItem).where(WorkItem.analysis_id == old.id, WorkItem.kind == "plan")).all())
    fb = feedback_of(session, [w.id for w in items])
    for w in items:
        if w.inactive_reason:
            continue
        if fb.get(w.id):
            kept += 1
            continue
        w.inactive_reason, w.inactive_at = "replaced", now()
        w.inactive_note = f"第 {old.id} 次分析被第 {by.id} 次分析替换，这条还没有反馈，关闭"
        session.add(w)
        closed += 1
    session.flush()
    return {"closed": closed, "kept": kept}


# ---------- 核实任务 ----------


def _items_of_task(session: Session, task_id: int) -> list[WorkItem]:
    return list(session.exec(select(WorkItem).where(WorkItem.task_id == task_id).order_by(WorkItem.generation)).all())


def _new_verify(session: Session, task: VerificationTask, generation: int, start: date, due: date | None,
                note: str = "") -> WorkItem:
    item = WorkItem(kind="verify", uniq=verify_uniq(task.id, generation), customer_id=task.customer_id,
                    task_id=task.id, generation=generation, action_id=task.action_id or "",
                    purpose=task.question + (f"（{note}）" if note else ""), owner=task.owner or task.team,
                    ask_role=task.ask_role, start_date=start, due_date=due)
    session.add(item)
    session.flush()
    return item


ROUND_NOTE = re.compile(r"（(取消后重开|第 \d+ 轮已反馈，证据仍不够，再跟进)）$")  # _new_verify 加在问法后的轮次说明


def sync_verify(session: Session, task: VerificationTask, day: date, due_days: int = 7) -> None:
    """按核实任务的当前状态同步它的行动（幂等）：
    - 任务进行中：没有有效的一轮就新建一轮（首派或取消后重开，不继承旧反馈）；
      最新一轮已反馈且反馈都抽取完、任务仍在（证据仍缺）→ 再派一轮跟进。保存反馈的瞬间还在抽取，不会重复派。
    - 任务取消或完成：还没反馈的那一轮关闭；已反馈的留着。"""
    if task.id is None:
        return
    items = _items_of_task(session, task.id)
    last = items[-1] if items else None
    if task.status in (TaskStatus.TODO, TaskStatus.DOING):
        if last is None or last.inactive_reason:
            start = min(day, task.due_date) if task.due_date else day
            _new_verify(session, task, (last.generation + 1) if last else 1, start, task.due_date,
                        "取消后重开" if last else "")
            return
        visits = feedback_of(session, [last.id]).get(last.id, [])
        # 反馈都抽取完、都不晚于判定日（晚于判定日的证据今天还不算），任务仍在 → 证据仍不够，再派一轮
        if visits and all(v.extract_state == "done" and v.last_contact and v.last_contact <= day for v in visits):
            _new_verify(session, task, last.generation + 1, day, day + timedelta(days=due_days),
                        f"第 {last.generation} 轮已反馈，证据仍不够，再跟进")
        else:
            if last.ask_role != task.ask_role or not last.owner:
                last.ask_role, last.owner = task.ask_role, last.owner or task.owner or task.team
                session.add(last)
            # 同一维度换了问法（任务沿用）：还没反馈的这一轮跟着换成新问法；已反馈的保留当时的问法
            if not visits and not last.purpose.startswith(task.question):
                m = ROUND_NOTE.search(last.purpose)
                last.purpose = task.question + (m.group(0) if m else "")
                session.add(last)
        return
    if last is not None and not last.inactive_reason and not has_feedback(session, last.id):
        last.inactive_reason, last.inactive_at = "cancelled", now()
        last.inactive_note = task.result or "规则判定这个问题已不用再问，或任务已关闭"
        session.add(last)
        session.flush()


def close_customer(session: Session, customer_id: str, reason: str) -> int:
    """客户删除：这家客户还没反馈的行动全部关闭。"""
    n = 0
    for w in session.exec(select(WorkItem).where(WorkItem.customer_id == customer_id, WorkItem.inactive_reason == "")).all():
        if has_feedback(session, w.id):
            continue
        w.inactive_reason, w.inactive_note, w.inactive_at = "cancelled", reason, now()
        session.add(w)
        n += 1
    session.flush()
    return n


# ---------- 迁移 ----------


def backfill(session: Session) -> dict:
    """老库回填行动，可重复执行、不重派：
    - 方案动作只回填「生效」的方案分析（已替换、试算、诊断不回填）；
    - 核实任务按原任务 ID 回填进行中（待处理、处理中）的那些，第 1 轮；已取消、历史已完成的留档不进清单。
    返回本次新增的条数。"""
    from . import qualification as qual

    plans = 0
    for row in session.exec(select(PlanAnalysis).where(PlanAnalysis.status == "effective").order_by(PlanAnalysis.id)).all():
        plans += len(dispatch_plan(session, row))
    have = {t for t in session.exec(select(WorkItem.task_id).where(WorkItem.task_id.is_not(None))).all()}
    day = qual.clock(session) if qual.enabled(session) else date.today()
    verify = 0
    for task in session.exec(select(VerificationTask).where(
            VerificationTask.status.in_([TaskStatus.TODO, TaskStatus.DOING])).order_by(VerificationTask.id)).all():
        if task.id in have:
            continue
        start = min(day, task.due_date) if task.due_date else day
        _new_verify(session, task, 1, start, task.due_date)
        verify += 1
    session.commit()
    return {"plan": plans, "verify": verify}


# ---------- 清单、反馈 ----------

STATUS_TEXT = {"done": "已反馈", "overdue": "逾期", "todo": "待办", "replaced": "方案已被替换", "cancelled": "已取消"}
STATUS_ORDER = {"overdue": 0, "todo": 1, "done": 2, "replaced": 3, "cancelled": 4}
EXTRACT_TEXT = {"none": "抽取中", "running": "抽取中", "done": "已抽取", "failed": "抽取失败"}


class FeedbackError(ValueError):
    pass


def status_of(item: WorkItem, visits: list[CustomerVisit], day: date) -> tuple[str, bool]:
    """(状态, 是否迟报)。先排除已关闭；截至 D 有反馈 → 已反馈；无反馈且 D 晚于截止日 → 逾期；其余待办。
    截止日当天仍可反馈；允许迟报（反馈日晚于截止日）并标迟到。"""
    if item.inactive_reason:
        return item.inactive_reason, False
    upto = [v for v in visits if v.last_contact and v.last_contact <= day]
    if upto:
        first = min(v.last_contact for v in upto)
        return "done", bool(item.due_date and first > item.due_date)
    if item.due_date and day > item.due_date:
        return "overdue", False
    return "todo", False


def _dim_summary(cfg, rows) -> str:
    parts = []
    for r in rows:
        if r.kind != "dim" or not r.value or r.dimension not in cfg.dims:
            continue
        scope = f"（{r.scope_key}）" if r.dimension == "M" and r.scope_key else ""
        parts.append(f"{cfg.dims[r.dimension].name}{scope} {r.value} 级")
    return "、".join(dict.fromkeys(parts))


def counts_of(rows: list[dict]) -> dict:
    """清单、驾驶舱、助手共用的计数口径：已取消、已替换的不算；未完成 = 待办 + 逾期。"""
    live = [r for r in rows if r["status"] in ("todo", "overdue", "done")]
    out = {s: sum(1 for r in live if r["status"] == s) for s in ("todo", "overdue", "done")}
    out["open"] = out["todo"] + out["overdue"]
    out["closed"] = len(rows) - len(live)
    out["by_kind"] = {k: {"open": sum(1 for r in live if r["kind"] == k and r["status"] != "done"),
                          "done": sum(1 for r in live if r["kind"] == k and r["status"] == "done")}
                      for k in KIND_TEXT}
    return out


def reporting_day(session: Session) -> date:
    """行动进度截止日。回放样例含将来拜访，试算和诊断不推动行动进度。"""
    from . import qualification as qual

    last_visit = session.exec(select(func.max(CustomerVisit.last_contact))).one()
    last_plan = session.exec(select(func.max(PlanAnalysis.as_of)).where(PlanAnalysis.status == "effective")).one()
    return max(qual.clock(session), last_visit or date.min, last_plan or date.min)


def feedback_limit(session: Session) -> date:
    """允许完整的 90 天演示窗口，不由用户提交的拜访日期继续向后推。"""
    from . import qualification as qual

    return max(qual.clock(session), qual.business_today()) + timedelta(days=90)


def list_view(session: Session, day: date | None = None) -> dict:
    """行动清单：全部行动（含已关闭的，前端默认隐藏），每条附来源、状态（按日期 D 算）、反馈拜访及抽取进度。只读。"""
    from ..models import Action, ContactLog, Customer, QualEvidence, QualEvidenceStatus
    from . import analysis as svc
    from . import qualification as qual

    default_day = reporting_day(session)
    day = day or default_day
    cfg = qual.rules()
    items = list(session.exec(select(WorkItem).where(
        (WorkItem.start_date.is_(None)) | (WorkItem.start_date <= day)).order_by(WorkItem.id)).all())
    fb = feedback_of(session, [w.id for w in items])
    visit_ids = [v.id for rows in fb.values() for v in rows]
    evidence = defaultdict(list)
    if visit_ids:
        for r in session.exec(select(QualEvidence).where(QualEvidence.visit_id.in_(visit_ids),
                                                         QualEvidence.status == QualEvidenceStatus.ACTIVE)).all():
            evidence[r.visit_id].append(r)
    analyses = {a.id: a for a in session.exec(select(PlanAnalysis)).all()}
    tasks = {t.id: t for t in session.exec(select(VerificationTask)).all()}
    customers = {c.id: c for c in session.exec(select(Customer)).all()}
    actions = {a.id: a for a in session.exec(select(Action)).all()}
    touches = defaultdict(list)
    for c in session.exec(select(ContactLog).where(ContactLog.task_id.is_not(None)).order_by(ContactLog.id)).all():
        touches[c.task_id].append(c)
    latest_gen = {}
    for w in items:
        if w.task_id is not None:
            latest_gen[w.task_id] = max(latest_gen.get(w.task_id, 0), w.generation)
    rows = []
    for w in items:
        visits = fb.get(w.id, [])
        status, late = status_of(w, visits, day)
        c = customers.get(w.customer_id)
        a = actions.get(w.action_id)
        row = {
            "id": w.id, "kind": w.kind, "kind_text": KIND_TEXT.get(w.kind, w.kind),
            "customer_id": w.customer_id, "customer_name": c.name if c else "（客户已删除）",
            "segment_id": c.segment_id if c else "",
            "action_id": w.action_id, "action_name": a.name if a else "",
            "purpose": w.purpose, "target_dims": w.target_dims or [], "conditions": w.conditions or [],
            "owner": w.owner, "ask_role": w.ask_role,
            "start_date": w.start_date, "due_date": w.due_date,
            "status": status, "status_text": STATUS_TEXT.get(status, status), "late": late,
            "inactive_note": w.inactive_note,
            "feedback": [], "extracting": False,
        }
        if w.kind == "plan":
            p = analyses.get(w.analysis_id)
            row["source"] = {"analysis_id": w.analysis_id, "as_of": p.as_of if p else None,
                             "goal_label": svc.GOALS.get(p.goal, p.goal) if p else "",
                             "analysis_status": p.status if p else "",
                             "text": f"第 {w.analysis_id} 次方案分析" + (f"（{p.as_of}，{svc.GOALS.get(p.goal, p.goal)}）" if p else "")}
        else:
            t = tasks.get(w.task_id)
            seen = touches.get(w.task_id, [])
            row["source"] = {"task_id": w.task_id, "generation": w.generation,
                             "origin": t.origin if t else "", "priority": t.priority if t else 0,
                             "star": bool(t and t.star), "task_status": t.status if t else "",
                             "touch_status": seen[-1].outcome if seen else "not_asked",
                             "followed_up": latest_gen.get(w.task_id, 0) > w.generation,
                             "text": f"核实任务 #{w.task_id}" + (f" 第 {w.generation} 轮" if w.generation > 1 else "")}
            # 已反馈但问题还在（证据仍不够）：标「仍待核」
            row["still_open"] = bool(status == "done" and t and t.status in (TaskStatus.TODO, TaskStatus.DOING))
        for v in visits:
            running = v.extract_state in ("none", "running")
            row["extracting"] = row["extracting"] or running
            row["simulated"] = row.get("simulated", False) or v.is_simulated
            row["feedback"].append({
                "visit_id": v.id, "last_contact": v.last_contact, "source": v.source, "known_signal": v.known_signal,
                "status": v.status, "pending_item": v.pending_item, "note": v.note,
                "extract_state": v.extract_state, "extract_text": EXTRACT_TEXT.get(v.extract_state, v.extract_state),
                "extract_error": v.extract_error,
                "after_day": bool(v.last_contact and v.last_contact > day),
                "late": bool(v.last_contact and w.due_date and v.last_contact > w.due_date),
                "extracted": _dim_summary(cfg, evidence.get(v.id, [])) if v.extract_state == "done" else "",
                "simulated": v.is_simulated, "sim_batch_id": v.sim_batch_id, "sim_generator": v.sim_generator,
            })
        rows.append(row)
    rows.sort(key=lambda r: (STATUS_ORDER.get(r["status"], 9), r["due_date"] or date.max,
                             r["source"].get("priority") or 0, r["id"]))
    return {"day": day, "clock": qual.clock(session), "default_day": default_day,
            "feedback_limit": feedback_limit(session), "rows": rows, "counts": counts_of(rows)}


def add_feedback(session: Session, item_id: int, data: dict) -> tuple[CustomerVisit, list, bool]:
    """在行动上反馈 = 新增一条拜访并关联这条行动。返回 (拜访, 待抽取, 是否新写)。
    客户由行动绑定；同一请求幂等键重试不重复写；已关闭的行动不能反馈；反馈日不能早于行动开始日。"""
    from ..models import ContactLog
    from . import visits as visit_svc

    item = session.get(WorkItem, item_id)
    if item is None:
        raise LookupError("行动不存在")
    key = str(data.get("request_key") or "").strip()[:80]
    if key:
        same = session.exec(select(CustomerVisit).where(CustomerVisit.request_key == key)).first()
        if same is not None:
            if same.work_item_id != item.id:
                raise FeedbackError("这次请求已用于另一条行动的反馈，请刷新后重试")
            return same, [], False
    if item.inactive_reason:
        raise FeedbackError(f"这条行动{STATUS_TEXT.get(item.inactive_reason, '已关闭')}，不能再反馈")
    if data.get("customer_id") and data["customer_id"] != item.customer_id:
        raise FeedbackError("反馈的客户与行动不符")
    raw_day = data.get("last_contact")
    if raw_day in (None, ""):
        raise FeedbackError("请填写拜访日期")
    day = visit_svc.parse_date(raw_day)
    limit = feedback_limit(session)
    if day > limit:
        raise FeedbackError(f"反馈日期不能晚于 {limit}（业务日和回放日中较晚的一天往后 90 天）")
    if item.start_date and day < item.start_date:
        raise FeedbackError(f"反馈日期不能早于这条行动的开始日 {item.start_date}")
    if not str(data.get("known_signal") or "").strip():
        raise FeedbackError("请填写客户原话（已知信号）")
    if not str(data.get("source") or "").strip():
        raise FeedbackError("请填写证据来源")
    fields = {k: data.get(k) for k in ("known_signal", "source", "status", "pending_item", "note") if data.get(k) is not None}
    visit, jobs = visit_svc.create_visit(session, {"id": item.customer_id, "last_contact": day.isoformat(), **fields})
    visit.work_item_id, visit.request_key = item.id, key
    session.add(visit)
    person, channel = str(data.get("person") or "").strip(), str(data.get("channel") or "").strip()
    if person and channel:  # 反馈附实际联系对象、渠道和答复结果：按拜访记一次触达
        outcome = data.get("outcome") if data.get("outcome") in ("no_answer", "answered") else "answered"
        session.add(ContactLog(customer_id=item.customer_id, on_date=day, channel=channel, person=person,
                               outcome=outcome, task_id=item.task_id, note=f"行动反馈（拜访 #{visit.id}）"))
    session.flush()
    return visit, jobs, True


def analysis_summary(session: Session, row: PlanAnalysis) -> dict:
    """方案详情页用：这份方案下发了几条行动、几条已反馈（含模拟）、几条关闭，以及最近的模拟批次。"""
    from ..models import SimBatch

    items = list(session.exec(select(WorkItem).where(WorkItem.analysis_id == row.id)).all())
    fb = feedback_of(session, [w.id for w in items])
    batches = session.exec(select(SimBatch).where(SimBatch.analysis_id == row.id).order_by(SimBatch.id.desc())).all()
    return {"day": reporting_day(session), "dispatched": len(items), "open": sum(1 for w in items if not w.inactive_reason and not fb.get(w.id)),
            "fed_back": sum(1 for w in items if fb.get(w.id)),
            "simulated": sum(1 for w in items if any(v.is_simulated for v in fb.get(w.id, []))),
            "closed": sum(1 for w in items if w.inactive_reason and not fb.get(w.id)),
            "batches": [{"id": b.id, "state": b.state, "written": b.written, "skipped": len(b.skipped or [])} for b in batches[:5]]}
