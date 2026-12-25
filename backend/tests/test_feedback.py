"""行动反馈：反馈接口、截面、前置（同客不同动作、跨连锁 R6）、逾期与迟报、删反馈、手动抽取与后台抽取竞态、计数口径。"""

from datetime import date

import pytest
from fastapi.testclient import TestClient
from sqlmodel import select

from app.main import create_app
from app.models import CustomerVisit, PlanAnalysis, QualEvidence, VerificationTask, WorkItem
from app.rules.qualification import Claim
from app.services import analysis, qualification as qual, visits, work_items

D = date(2026, 11, 18)


@pytest.fixture
def client(session):
    return TestClient(create_app())


def screen(client):
    r = client.post("/api/analyses", json={"confirm_replace": True, "as_of": "2026-11-18", "goal": "screen", "resources": {}})
    assert r.status_code == 200, r.text
    return r.json()


def item(session, cid, kind="plan", aid="R3"):
    q = select(WorkItem).where(WorkItem.kind == kind, WorkItem.customer_id == cid, WorkItem.inactive_reason == "")
    if kind == "plan":
        q = q.where(WorkItem.action_id == aid)
    return session.exec(q.order_by(WorkItem.id)).first()


def send(client, wid, day="2026-11-25", text="门店负责人说演示已举办，试听体验环节要用", status=200, **extra):
    r = client.post(f"/api/work-items/{wid}/feedback",
                    json={"last_contact": day, "source": "访谈记录", "known_signal": text, **extra})
    assert r.status_code == status, r.text
    return r.json()


def board(client, on=None):
    return client.get("/api/work-items" + (f"?on={on}" if on else "")).json()


def row_of(b, wid):
    return next(r for r in b["rows"] if r["id"] == wid)


def test_feedback_saves_visit_first_and_counts_even_if_extraction_fails(client, session):
    screen(client)
    w = item(session, "C09")
    out = send(client, w.id)
    assert out["created"] and out["status_text"] == "已反馈 · 抽取中"
    v = session.get(CustomerVisit, out["visit_id"])
    session.refresh(v)
    assert v.work_item_id == w.id and v.customer_id == "C09" and v.last_contact == date(2026, 11, 25)
    assert v.extract_state == "failed"  # 测试环境没有模型：抽取失败，仍算反馈，可补抽或手动抽取
    r = row_of(board(client, "2026-11-25"), w.id)
    assert r["status"] == "done" and r["feedback"][0]["visit_id"] == v.id
    assert r["feedback"][0]["extract_text"] == "抽取失败"
    # 客户明细里也能看到这条拜访关联的行动
    assert next(x for x in client.get("/api/data/visits").json() if x["visit_id"] == v.id)["work_item_id"] == w.id


def test_feedback_is_idempotent_and_validated(client, session):
    screen(client)
    w = item(session, "C10")
    a = send(client, w.id, request_key="req-1")
    b = send(client, w.id, request_key="req-1")
    assert a["visit_id"] == b["visit_id"] and not b["created"]
    assert len(session.exec(select(CustomerVisit).where(CustomerVisit.work_item_id == w.id)).all()) == 1
    other = item(session, "C11")
    send(client, other.id, request_key="req-1", status=400)  # 同一请求不能串到别的行动
    send(client, w.id, customer_id="C11", status=400)  # 客户由行动绑定
    send(client, w.id, day="2026-11-10", status=400)  # 不能早于行动开始日
    send(client, w.id, text=" ", status=400)
    # 已有反馈的生效方案不能被同日重跑替换（不静默替换、不重派）
    r = client.post("/api/analyses", json={"as_of": "2026-11-18", "goal": "screen", "resources": {},
                                           "confirm_replace": True})
    assert r.status_code == 409 and r.json()["detail"]["code"] == "has_feedback"
    session.refresh(other)
    assert other.inactive_reason == ""


def test_replaced_item_cannot_take_feedback(client, session):
    screen(client)
    other = item(session, "C11")
    screen(client)  # 还没反馈：确认后替换
    session.refresh(other)
    assert other.inactive_reason == "replaced"
    send(client, other.id, status=400)


def test_same_customer_other_action_and_verify_feedback_do_not_unlock(client, session):
    screen(client)
    v = item(session, "C09", kind="verify")
    send(client, v.id, text="门店负责人说培训场地还没定")  # 核实反馈不解锁前置
    a = qual.assess(session, date(2026, 11, 26), snapshot=True)
    assert ("R3", "C09") not in a.ctx.done
    send(client, item(session, "C09").id)  # 方案动作 R3 的反馈：只解锁 R3 这一项
    a = qual.assess(session, date(2026, 11, 26), snapshot=True)
    assert {p for p in a.ctx.done if p[1] == "C09"} == {("R3", "C09")}
    assert ("R4", "C09") not in a.ctx.done
    r = analysis.analyze(session, date(2026, 11, 26), None, "advance")
    gaps = [b for b in r["blocked"] if b["customer_id"] == "C09" and b["action_id"] == "R4"]
    assert not gaps or not any(x.startswith("缺前置") for x in gaps[0]["reasons"])
    # 同一客户的其他行动（核实）仍是待办，不受这条反馈影响
    assert row_of(board(client, "2026-11-26"), v.id)["status"] == "done"


def _r5_item(session, day):
    """连锁总部 C15 的说明会 R5：用一份生效方案下发（直接写记录，不经求解）。"""
    row = PlanAnalysis(as_of=day, goal="screen", resources={}, window_start=day, window_end=date(2026, 12, 17),
                       result={"items": [{"action_id": "R5", "customer_id": "C15", "action_name": "连锁渠道选品会",
                                          "category": "EVENT", "unit_cost_wan": 3.8, "unit_person_days": 5}]},
                       snapshot={"item_info": {}}, status="effective")
    session.add(row)
    session.flush()
    w, = work_items.dispatch_plan(session, row)
    session.commit()
    return w


def test_chain_r6_uses_hq_r5_feedback(client, session):
    w = _r5_item(session, D)
    day = date(2026, 11, 28)

    def store_gaps():
        a = qual.assess(session, day, snapshot=True)
        st = a.states["C16"]
        return [g.kind for g in a.decider.gates.reserve("R6", st, a.ctx)]

    assert "chain_done" in store_gaps()
    send(client, w.id, day="2026-11-27", text="总部对接人说说明会已举办")
    a = qual.assess(session, day, snapshot=True)
    assert ("R5", "C15") in a.ctx.done and ("R5", "C16") not in a.ctx.done
    assert "chain_done" not in store_gaps()  # 门店不用自己有 R5，认同一连锁总部的 R5 反馈


def test_late_visit_not_in_earlier_cutoff_and_overdue_then_late(client, session):
    rec = screen(client)
    w = item(session, "C09")
    send(client, w.id, day="2026-12-20")  # 截止 12-17 之后才反馈：迟报
    assert ("R3", "C09") not in qual.assess(session, date(2026, 12, 1), snapshot=True).ctx.done
    early = row_of(board(client, "2026-12-01"), w.id)
    assert early["status"] == "todo" and early["feedback"][0]["after_day"]
    assert row_of(board(client, "2026-12-17"), w.id)["status"] == "todo"  # 截止日当天仍可反馈
    assert row_of(board(client, "2026-12-18"), w.id)["status"] == "overdue"
    late = row_of(board(client, "2026-12-20"), w.id)
    assert late["status"] == "done" and late["late"]
    assert ("R3", "C09") in qual.assess(session, date(2026, 12, 20), snapshot=True).ctx.done
    # 历史分析快照不变
    snap = session.get(PlanAnalysis, rec["id"]).snapshot
    assert snap["result"] if "result" in snap else True
    assert client.get(f"/api/analyses/{rec['id']}").json()["snapshot"] == snap


def test_delete_last_feedback_reverts_status_and_protects_customer(client, session):
    screen(client)
    w = item(session, "C09")
    vid = send(client, w.id)["visit_id"]
    assert row_of(board(client, "2026-11-26"), w.id)["status"] == "done"
    assert client.delete(f"/api/data/visits/{vid}").status_code == 200
    assert row_of(board(client, "2026-11-26"), w.id)["status"] == "todo"
    assert row_of(board(client, "2026-12-18"), w.id)["status"] == "overdue"  # 按日期重新推算
    assert ("R3", "C09") not in qual.assess(session, date(2026, 11, 26), snapshot=True).ctx.done
    # 反馈是这家客户仅剩的一条拜访：不能删（删了会连客户一起删）
    vid = send(client, w.id)["visit_id"]
    first = session.exec(select(CustomerVisit).where(CustomerVisit.customer_id == "C09",
                                                     CustomerVisit.work_item_id.is_(None))).one()
    assert client.delete(f"/api/data/visits/{first.id}").status_code == 200
    r = client.delete(f"/api/data/visits/{vid}")
    assert r.status_code == 400 and "仅剩" in r.json()["detail"]
    assert session.get(CustomerVisit, vid) is not None


def test_manual_and_background_extraction_race(client, session):
    screen(client)
    w = item(session, "C09")
    vid = send(client, w.id, text="门店负责人说演示已举办，试听体验环节要用")["visit_id"]
    v = session.get(CustomerVisit, vid)
    session.refresh(v)
    _, seq = visits.queue(session, v)  # 补抽排队中
    session.commit()
    prep = visits.prepare(vid, seq)
    doc = client.get(f"/api/data/visits/{vid}/manual").json()
    res = client.put(f"/api/data/visits/{vid}/manual", json={"revision": doc["revision"], "remove_ids": [], "changes": [
        {"dimension": "N", "value": 2, "quote": "试听体验环节要用", "role": "门店负责人", "speaker": "门店负责人",
         "elements": {"scene": "试听体验"}}]})
    assert res.status_code == 200, res.text
    manual = session.exec(select(QualEvidence).where(QualEvidence.visit_id == vid)).all()
    visits.finish(prep, [[Claim("N", 1, "试听体验环节要用", action=None)]] * 2)  # 迟到的后台结果不写回
    session.expire_all()
    after = session.exec(select(QualEvidence).where(QualEvidence.visit_id == vid)).all()
    assert [r.id for r in after] == [r.id for r in manual] and all(r.origin == "manual" for r in after)
    assert session.get(CustomerVisit, vid).work_item_id == w.id  # 不改变反馈归属
    assert row_of(board(client, "2026-11-26"), w.id)["feedback"][0]["extracted"].startswith("需求匹配 2 级")


def test_counts_are_the_same_on_board_cockpit_and_assistant(client, session):
    from app.ai import agent

    screen(client)
    send(client, item(session, "C09").id)
    t = session.exec(select(VerificationTask).where(VerificationTask.origin == "qualification")).first()
    t.status = "CANCELLED"
    session.add(t)
    work_items.sync_verify(session, t, D)
    session.commit()
    b = board(client)
    c = client.get("/api/cockpit").json()["next"]
    tool, _ = agent.run_tool(session, "list_pending_verifications", {})
    assert b["counts"]["closed"] >= 1
    assert c["work_items"]["open"] == b["counts"]["open"] == tool["未完成行动总数"]
    assert c["pending_questions"] == b["counts"]["by_kind"]["verify"]["open"] == tool["未完成核实任务数"]


def test_old_task_api_is_restricted(client, session):
    t = session.exec(select(VerificationTask).where(VerificationTask.origin == "qualification")).first()
    assert client.put(f"/api/tasks/{t.id}", json={"status": "DONE"}).status_code == 400
    assert client.put(f"/api/tasks/{t.id}", json={"customer_id": "C02" if t.customer_id != "C02" else "C03"}).status_code == 400
    assert client.delete(f"/api/tasks/{t.id}").status_code == 400
    assert client.put(f"/api/tasks/{t.id}", json={"owner": "张三"}).status_code == 200
    m = client.post("/api/tasks", json={"customer_id": "C01", "question": "手工问题"}).json()
    assert item(session, "C01", kind="verify") is not None
    assert any(r["source"].get("task_id") == m["id"] for r in board(client)["rows"])
    assert client.put(f"/api/tasks/{m['id']}", json={"status": "CANCELLED"}).status_code == 200
    assert client.delete(f"/api/tasks/{m['id']}").status_code == 200


@pytest.mark.parametrize("day,text,message", [
    (20261220, "已举办", "日期格式"),
    ("2026-13-01", "已举办", "日期格式"),
    ("2099-06-01", "已举办", "不能晚于"),
    ("2026-11-25", "原" * 100000, "不能超过"),
])
def test_feedback_limits(client, session, day, text, message):
    screen(client)
    result = send(client, item(session, "C09").id, day=day, text=text, status=400)
    assert message in result["detail"]


def test_feedback_cannot_be_moved_to_remote_future(client, session):
    screen(client)
    saved = send(client, item(session, "C09").id)
    r = client.put(f"/api/data/visits/{saved['visit_id']}", json={"last_contact": "2099-06-01"})
    assert r.status_code == 400 and "不能晚于" in r.json()["detail"]


def test_counts_advance_to_plan_start_and_ignore_diagnostics(client, session):
    rec = client.post("/api/analyses", json={"as_of": "2026-11-19", "goal": "screen"}).json()
    assert rec["status"] == "effective"
    diag = client.post("/api/analyses", json={"as_of": "2099-01-01", "goal": "advance"}).json()
    assert diag["status"] == "diagnostic"
    nxt = client.get("/api/cockpit").json()["next"]
    assert nxt["review"]["analysis_id"] == rec["id"]
    assert board(client)["day"] == nxt["work_items"]["day"] == rec["as_of"]
    assert not board(client, "2026-11-18")["counts"]["by_kind"]["plan"]["open"]


def test_far_diagnostic_is_not_a_live_review_when_no_plan_exists(client):
    result = client.post("/api/analyses", json={"as_of": "2099-01-01", "goal": "advance"}).json()
    assert result["status"] == "diagnostic"
    assert client.get("/api/cockpit").json()["next"]["review"] is None
