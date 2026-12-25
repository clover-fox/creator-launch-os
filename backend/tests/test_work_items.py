"""行动清单：统一行动表、迁移幂等、生效方案下发、替换、核实任务按轮次同步。"""

from datetime import date

import pytest

from sqlmodel import select

from app.db import init_db
from app.models import CustomerVisit, PlanAnalysis, TaskStatus, VerificationTask, WorkItem
from app.services import qualification as qual
from app.services import records, work_items

D = date(2026, 11, 18)


def plan_items(s, aid):
    return list(s.exec(select(WorkItem).where(WorkItem.analysis_id == aid).order_by(WorkItem.id)).all())


def feedback(s, item, day, text="门店负责人说演示已举办"):
    v = CustomerVisit(customer_id=item.customer_id, last_contact=day, known_signal=text, source="访谈记录",
                      work_item_id=item.id, extract_state="done")
    s.add(v)
    s.commit()
    return v


def test_sample_dispatches_open_verification_tasks_once(session):
    tasks = session.exec(select(VerificationTask).where(VerificationTask.status.in_([TaskStatus.TODO, TaskStatus.DOING]))).all()
    items = session.exec(select(WorkItem).where(WorkItem.kind == "verify")).all()
    assert tasks and len(items) == len(tasks)
    assert {w.task_id for w in items} == {t.id for t in tasks}
    assert all(w.generation == 1 and w.uniq == f"verify:{w.task_id}:1" for w in items)
    by_task = {t.id: t for t in tasks}
    for w in items:  # 问谁、问题、期限取自原任务
        t = by_task[w.task_id]
        assert w.customer_id == t.customer_id and w.due_date == t.due_date and w.purpose.startswith(t.question)
    # 再重算一次、再回填一次，都不重派
    qual.recompute(session, "测试")
    session.commit()
    assert work_items.backfill(session) == {"plan": 0, "verify": 0}
    assert len(session.exec(select(WorkItem)).all()) == len(items)


def test_effective_plan_dispatches_items_with_window_end_due(session):
    row = records.create(session, D, {}, "screen", confirm_replace=True)
    assert row.status == "effective" and row.result["items"]
    items = plan_items(session, row.id)
    assert len(items) == len(row.result["items"])
    assert {(w.customer_id, w.action_id) for w in items} == {(i["customer_id"], i["action_id"]) for i in row.result["items"]}
    for w in items:
        assert w.kind == "plan" and w.due_date == row.window_end and w.start_date == row.as_of
        assert w.uniq == f"plan:{row.id}:{w.customer_id}:{w.action_id}" and w.purpose and w.owner


def test_migration_rerun_does_not_redispatch(session):
    row = records.create(session, D, {}, "screen", confirm_replace=True)
    n = len(session.exec(select(WorkItem)).all())
    # 老库：行动表是空的，回填一次补齐，之后再跑不重派
    for w in session.exec(select(WorkItem)).all():
        session.delete(w)
    session.commit()
    first = work_items.backfill(session)
    assert first["plan"] == len(row.result["items"]) and first["verify"] > 0
    assert len(session.exec(select(WorkItem)).all()) == n
    assert work_items.backfill(session) == {"plan": 0, "verify": 0}
    init_db()  # 建表、补列、补索引可以重复执行
    init_db()
    assert work_items.backfill(session) == {"plan": 0, "verify": 0}
    assert len(session.exec(select(WorkItem)).all()) == n


def test_backfill_only_effective_plans(session):
    a = records.create(session, D, {}, "screen", confirm_replace=True)
    b = records.create(session, D, {}, "screen", confirm_replace=True)  # 同日重跑：a 被替换
    session.refresh(a)
    assert a.status == "replaced"
    for w in session.exec(select(WorkItem)).all():
        session.delete(w)
    session.commit()
    work_items.backfill(session)
    assert plan_items(session, a.id) == []
    assert len(plan_items(session, b.id)) == len(b.result["items"])


def test_trial_and_diagnostic_do_not_dispatch(session):
    records.create(session, D, {}, "screen", confirm_replace=True)
    before = len(session.exec(select(WorkItem).where(WorkItem.kind == "plan")).all())
    trial = records.create(session, date(2026, 12, 1), {}, "screen", confirm_replace=True)  # 时间窗和 11-18 的生效方案重叠
    assert trial.status in ("trial", "diagnostic")
    diag = records.create(session, D, {"budget_wan": 0}, "close", confirm_replace=True)
    assert diag.status == "diagnostic"
    assert plan_items(session, trial.id) == [] and plan_items(session, diag.id) == []
    assert len(session.exec(select(WorkItem).where(WorkItem.kind == "plan")).all()) == before


def test_same_day_rerun_needs_confirm_and_is_blocked_after_feedback(session):
    a = records.create(session, D, {}, "screen")
    old = plan_items(session, a.id)
    assert len(old) >= 2
    with pytest.raises(records.ReplaceError) as e:  # 同日已有生效方案：没确认不替换
        records.create(session, D, {}, "screen")
    assert e.value.code == "need_confirm"
    b = records.create(session, D, {}, "screen", confirm_replace=True)  # 确认后替换：旧方案的行动全部关闭
    for w in plan_items(session, a.id):
        session.refresh(w)
        assert w.inactive_reason == "replaced" and "替换" in w.inactive_note
    new = plan_items(session, b.id)
    assert len(new) == len(b.result["items"]) and all(not w.inactive_reason for w in new)
    assert {x["analysis_id"] for x in qual.effective_spend(session)} == {b.id}
    # 有了反馈：不能再替换（确认也不行），什么都不改
    feedback(session, new[0], D)
    n_items = len(session.exec(select(WorkItem)).all())
    with pytest.raises(records.ReplaceError) as e:
        records.create(session, D, {}, "screen", confirm_replace=True)
    assert e.value.code == "has_feedback"
    session.rollback()
    assert len(session.exec(select(WorkItem)).all()) == n_items
    assert session.get(PlanAnalysis, b.id).status == "effective"

def test_cancel_closes_round_and_reopen_starts_new_round(session):
    item = session.exec(select(WorkItem).where(WorkItem.kind == "verify")).first()
    task = session.get(VerificationTask, item.task_id)
    task.status = TaskStatus.CANCELLED
    session.add(task)
    work_items.sync_verify(session, task, D)
    session.commit()
    session.refresh(item)
    assert item.inactive_reason == "cancelled"
    task.status = TaskStatus.TODO
    work_items.sync_verify(session, task, D)
    session.commit()
    rounds = session.exec(select(WorkItem).where(WorkItem.task_id == task.id).order_by(WorkItem.generation)).all()
    assert [w.generation for w in rounds] == [1, 2] and rounds[1].inactive_reason == ""
    assert "重开" in rounds[1].purpose


def test_follow_up_only_after_extraction_finished(session):
    item = session.exec(select(WorkItem).where(WorkItem.kind == "verify")).first()
    task = session.get(VerificationTask, item.task_id)
    v = feedback(session, item, D, "客户说还要再问问")
    v.extract_state = "running"  # 保存的瞬间还在抽取：不派跟进
    session.add(v)
    work_items.sync_verify(session, task, D)
    assert len(session.exec(select(WorkItem).where(WorkItem.task_id == task.id)).all()) == 1
    v.extract_state = "done"  # 抽取完任务仍在（证据仍缺）：再派一轮
    session.add(v)
    work_items.sync_verify(session, task, D)
    work_items.sync_verify(session, task, D)  # 再同步一次不重复派
    rounds = session.exec(select(WorkItem).where(WorkItem.task_id == task.id).order_by(WorkItem.generation)).all()
    assert [w.generation for w in rounds] == [1, 2] and "再跟进" in rounds[1].purpose


def test_delete_customer_closes_open_items(session):
    from app.services import visits

    visits.delete_customer(session, "C09")
    session.commit()
    rows = session.exec(select(WorkItem).where(WorkItem.customer_id == "C09")).all()
    assert rows and all(w.inactive_reason == "cancelled" for w in rows)


def test_plan_item_records_targets_and_conditions(session):
    row = records.create(session, D, {}, "screen", confirm_replace=True)
    items = plan_items(session, row.id)
    assert all(isinstance(w.target_dims, list) and isinstance(w.conditions, list) for w in items)
    assert any(w.conditions for w in items)  # 首轮动作都还没到可执行的条件，写明先核实什么
    assert session.get(PlanAnalysis, row.id).snapshot["item_info"]
