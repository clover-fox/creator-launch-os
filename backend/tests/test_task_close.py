"""核实任务只在规则判定缺口补上时关闭：待核事项改写、新拜访还没抽完、时钟回拨、重算顺序都不能让任务提前关闭。"""

from datetime import date

from sqlmodel import select

from app.models import Setting, TaskStatus, VerificationTask, WorkItem
from app.services import qualification as qual
from app.services import visits


def open_tasks(session, cid=None):
    q = select(VerificationTask).where(VerificationTask.origin == "qualification",
                                       VerificationTask.status.in_([TaskStatus.TODO, TaskStatus.DOING]))
    if cid:
        q = q.where(VerificationTask.customer_id == cid)
    return {t.id: t for t in session.exec(q.order_by(VerificationTask.id)).all()}


def task_of(session, cid, question):
    return session.exec(select(VerificationTask).where(VerificationTask.customer_id == cid,
                                                       VerificationTask.question == question)).one()


def visit(session, cid, day="2026-11-18", text="回了短信，说下周再聊", pending=""):
    v, _jobs = visits.create_visit(session, {"id": cid, "last_contact": day, "known_signal": text,
                                             "source": "访谈记录", "pending_item": pending})
    visits.regrade(session, "test")
    session.commit()
    return v


def set_clock(session, day: str):
    row = session.get(Setting, qual.CLOCK)
    row.value = {**row.value, "as_of": day}
    session.add(row)
    session.commit()


def test_new_visit_without_pending_item_keeps_sales_task_open(session):
    """复现：C03 上次拜访写了待核「有无采购意向」（预算采购维度）；新拜访没写待核事项、也没抽出证据，
    预算采购仍不确定，任务不能被关闭。"""
    t = task_of(session, "C03", "有无采购意向")
    assert t.status == TaskStatus.TODO and t.dims == ["B"]
    before = set(open_tasks(session))
    visit(session, "C03")
    session.refresh(t)
    assert t.status == TaskStatus.TODO
    assert set(open_tasks(session)) == before  # 也没有关别的、开重复的
    live = session.exec(select(WorkItem).where(WorkItem.task_id == t.id, WorkItem.inactive_reason == "")).all()
    assert len(live) == 1  # 行动清单里这条核实还开着


def test_reworded_pending_item_reuses_the_same_task(session):
    """待核事项换了说法、核实的还是同一维度：沿用原任务（编号、行动清单那一轮不变），问法更新，不关旧开新。"""
    t = task_of(session, "C05", "联系人是谁")
    n = len(open_tasks(session, "C05"))
    visit(session, "C05", pending="联系人的门店和电话")
    session.refresh(t)
    assert t.status == TaskStatus.TODO and t.question == "联系人的门店和电话" and t.dims == ["K"]
    assert len(open_tasks(session, "C05")) == n
    live = session.exec(select(WorkItem).where(WorkItem.task_id == t.id, WorkItem.inactive_reason == "")).all()
    assert len(live) == 1 and live[0].generation == 1 and live[0].purpose.startswith("联系人的门店和电话")


def test_running_extraction_and_clock_rewind_do_not_close_tasks(session):
    """新拜访还在抽取（截面里已是最近一次，但证据没算上）、回放时钟回拨再拨回：开着的任务一条不少，也不重复。"""
    before = set(open_tasks(session))
    v = visit(session, "C11", pending="下次带资料")
    assert v.extract_state == "running"
    assert set(open_tasks(session)) >= before
    set_clock(session, "2026-11-05")
    visits.regrade(session, "clock-back")
    session.commit()
    assert set(open_tasks(session)) >= before
    set_clock(session, "2026-11-18")
    visits.regrade(session, "clock-forward")
    session.commit()
    now = open_tasks(session)
    assert set(now) >= before
    keys = [t.key for t in now.values()]
    assert len(keys) == len(set(keys))


def test_gap_filled_rule(session):
    """缺口补上的判定：同一维度还有派出的任务 → 没补上；维度等级比派出时高 → 补上；整家不再派核实 → 补上；
    等级没变 → 没补上。"""
    a = qual.assess(session)
    c09 = a.states["C09"]
    assert c09.dim("N") == 2
    rows = [r for r in a.tasks if r["customer_id"] == "C09" and r["dispatch"]]
    assert not any("N" in r["dims"] for r in rows)
    t = VerificationTask(customer_id="C09", question="旧问法", origin="qualification", dims=["N"],
                         basis={"as_of": "2026-11-10", "dims": {"N": 1}})
    assert qual.gap_filled(a, t)  # N 从 1 升到 2
    t.basis = {"as_of": "2026-11-25", "dims": {"N": 1}}
    assert not qual.gap_filled(a, t)  # 派出日晚于判定日（时钟回拨）：判不了，保留
    t.basis = {"as_of": "2026-11-10", "dims": {"N": 2}}
    assert not qual.gap_filled(a, t)  # 等级没变
    t.dims, t.basis = ["K"], {"as_of": "2026-11-10", "dims": {"K": 0}}
    assert not qual.gap_filled(a, t)  # 还有派出的任务问 K（K2+M2）
    a.tasks = [r for r in a.tasks if r["customer_id"] != "C09"]
    t.dims, t.basis = ["N"], {"as_of": "2026-11-10", "dims": {"N": 2}}
    assert not qual.gap_filled(a, t)  # 只是这次没派任务、等级也没升：不算补上
    a.decisions["C09"].kind = "合规阻断"
    assert qual.gap_filled(a, t)  # 规则判定整家不再派核实


def test_sync_is_idempotent_and_order_independent(session):
    """连续重算两次结果相同；先重算再加拜访、先加拜访再重算，开着的任务集合一致。"""
    visits.regrade(session, "again")
    session.commit()
    once = {i: (t.key, t.question) for i, t in open_tasks(session).items()}
    visits.regrade(session, "again")
    session.commit()
    assert {i: (t.key, t.question) for i, t in open_tasks(session).items()} == once
    visit(session, "C15", day="2026-11-17")
    after = set(open_tasks(session))
    visits.regrade(session, "again")
    session.commit()
    assert set(open_tasks(session)) == after and after >= set(once)
    assert date.fromisoformat(session.get(Setting, qual.CLOCK).value["as_of"]) == date(2026, 11, 18)


def test_old_db_tasks_get_dims_before_first_regrade(session):
    """老库迁移：任务没记维度。启动时先补记（可重复执行），之后新拜访改写待核事项也不会提前关闭。"""
    for t in open_tasks(session).values():
        t.dims, t.basis = None, None
        session.add(t)
    session.commit()
    assert qual.backfill_task_dims(session) == len(open_tasks(session))
    assert qual.backfill_task_dims(session) == 0  # 重复执行不再改
    assert all(t.dims and t.basis["as_of"] == "2026-11-18" for t in open_tasks(session).values())
    t = task_of(session, "C03", "有无采购意向")
    visit(session, "C03")
    session.refresh(t)
    assert t.status == TaskStatus.TODO


def test_dims_guessed_from_question_when_missing(session):
    cfg = qual.rules()
    assert qual.guess_dims(cfg, "有无采购意向") == ["B"]
    assert qual.guess_dims(cfg, "评估对接人（K2）和双方确认的日期（M2）") == ["K", "M"]
    assert qual.guess_dims(cfg, "补记有效触达日志") == []
    a = qual.assess(session)
    t = VerificationTask(customer_id="C03", question="有无采购意向", origin="qualification")
    assert not qual.gap_filled(a, t)  # 推断出 B，这家还在派核实、等级无从比较：保留
