"""模拟反馈（演示用）：逐条 / 按方案批量、跳过并报告、日期限制在窗口内、清理先预览再按批次撤回、重置防回写；
三轮演示路线；额度提醒；CSV 回导不丢模拟标记。"""

from datetime import date

import pytest
from fastapi.testclient import TestClient
from sqlmodel import select

from app.ai import simulate
from app.main import create_app
from app.models import CustomerVisit, PlanAnalysis, QualEvidence, QualEvidenceStatus, SimBatch, WorkItem
from app.services import sim_feedback as sim
from app.services.sample import load_sample


@pytest.fixture
def client(session, monkeypatch):
    monkeypatch.setattr(simulate, "is_configured", lambda task="explain": False)  # 模型不可用：走规则模板
    return TestClient(create_app())


def analyze(c, day="2026-11-18", goal="screen", **res):
    r = c.post("/api/analyses", json={"confirm_replace": True, "as_of": day, "goal": goal, "resources": res})
    assert r.status_code == 200, r.text
    return r.json()


def plan_items(session, aid):
    return list(session.exec(select(WorkItem).where(WorkItem.analysis_id == aid).order_by(WorkItem.id)).all())


def simulated(session):
    return list(session.exec(select(CustomerVisit).where(CustomerVisit.is_simulated == True)).all())  # noqa: E712


def test_batch_by_plan_writes_marked_feedback_within_window(client, session):
    rec = analyze(client)
    b = client.post("/api/work-items/simulate", json={"analysis_id": rec["id"]}).json()
    b = client.get(f"/api/work-items/simulate/{b['id']}").json()
    assert b["state"] == "done" and b["generator"] == "template" and b["written"] == 3 and b["skipped"] == []
    rows = simulated(session)
    assert len(rows) == 3
    for v in rows:
        assert v.sim_batch_id == b["id"] and v.sim_generator == "template" and v.work_item_id
        assert rec["window_start"] <= v.last_contact.isoformat() <= rec["window_end"]
        assert "模拟反馈" in v.note and v.extract_state == "failed"  # 同一写入路径；测试没有模型，抽取失败仍算反馈
    board = client.get(f"/api/work-items?on={rec['window_end']}").json()
    fed = [r for r in board["rows"] if r["kind"] == "plan"]
    assert all(r["status"] == "done" and r["simulated"] and r["feedback"][0]["simulated"] for r in fed)
    assert client.get(f"/api/analyses/{rec['id']}").json()["work_items"]["simulated"] == 3
    cockpit = client.get("/api/cockpit").json()
    assert all(it["simulated"] for it in cockpit["rounds"][0]["items"])


def test_repeat_manual_and_replaced_are_skipped_and_reported(client, session):
    rec = analyze(client)
    items = plan_items(session, rec["id"])
    one = client.post("/api/work-items/simulate", json={"item_ids": [items[0].id]}).json()
    assert one["total"] == 1
    again = client.post("/api/work-items/simulate", json={"item_ids": [items[0].id]}).json()
    assert again["skipped"][0]["reason"] == "已有模拟反馈（重复请求）" and again["state"] == "done"
    r = client.post(f"/api/work-items/{items[1].id}/feedback",
                    json={"last_contact": "2026-11-20", "source": "访谈记录", "known_signal": "门店负责人说演示改期了"})
    assert r.status_code == 200
    whole = client.post("/api/work-items/simulate", json={"analysis_id": rec["id"]}).json()
    reasons = {s["item_id"]: s["reason"] for s in whole["skipped"]}
    assert reasons == {items[0].id: "已有模拟反馈（重复请求）", items[1].id: "已有人工反馈"}
    assert len(simulated(session)) == 2
    # 已有反馈的方案不能被同日重跑替换
    r = client.post("/api/analyses", json={"confirm_replace": True, "as_of": "2026-11-18", "goal": "screen", "resources": {}})
    assert r.status_code == 409


def test_replaced_plan_items_are_skipped(client, session):
    rec = analyze(client)
    rec2 = analyze(client)  # 还没反馈：确认后替换，旧方案的行动关闭，模拟时跳过；被替换的方案不能整份模拟
    session.expire_all()
    left = client.post("/api/work-items/simulate", json={"item_ids": [w.id for w in plan_items(session, rec["id"])]}).json()
    assert {s["reason"] for s in left["skipped"]} == {"方案已被替换"}
    assert client.post("/api/work-items/simulate", json={"analysis_id": rec["id"]}).status_code == 400
    assert rec2["status"] == "effective"


def test_verify_item_answer_follows_question(client, session):
    w = session.exec(select(WorkItem).where(WorkItem.kind == "verify")).first()
    client.post("/api/work-items/simulate", json={"item_ids": [w.id]})
    v, = simulated(session)
    q = w.purpose.split("（")[0]
    assert q in v.known_signal and "已举办" not in v.known_signal  # 按问题生成，不套 R 动作模板
    assert w.start_date <= v.last_contact <= (w.due_date or v.last_contact)


def test_cleanup_preview_then_by_batch_keeps_real_feedback(client, session):
    rec = analyze(client)
    items = plan_items(session, rec["id"])
    real = client.post(f"/api/work-items/{items[0].id}/feedback",
                       json={"last_contact": "2026-11-20", "source": "访谈记录", "known_signal": "门店负责人说演示已举办"}).json()
    b = client.post("/api/work-items/simulate", json={"analysis_id": rec["id"]}).json()
    snap = session.get(PlanAnalysis, rec["id"]).snapshot
    pre = client.post("/api/work-items/simulate/cleanup", json={"batch_id": b["id"], "preview": True}).json()
    assert pre["visits"] == 2 and len(simulated(session)) == 2  # 预览不改库
    sim_ids = [v.id for v in simulated(session)]
    done = client.post("/api/work-items/simulate/cleanup", json={"batch_id": b["id"], "preview": False}).json()
    assert done["visits"] == 2
    session.expire_all()
    assert simulated(session) == [] and session.get(CustomerVisit, real["visit_id"]) is not None
    ev = session.exec(select(QualEvidence).where(QualEvidence.visit_id.in_(sim_ids))).all()
    assert all(e.status == QualEvidenceStatus.WITHDRAWN for e in ev)
    board = client.get("/api/work-items?on=2026-12-01").json()
    status = {r["id"]: r["status"] for r in board["rows"]}
    assert status[items[0].id] == "done" and status[items[1].id] == "todo" and status[items[2].id] == "todo"
    assert session.get(PlanAnalysis, rec["id"]).snapshot == snap  # 已存方案、花费、快照不改
    assert session.get(SimBatch, b["id"]).state == "cleared"


def test_reset_drops_in_flight_batch_and_blocks_late_write(client, session):
    rec = analyze(client)
    batch, _ = sim.start(session, analysis_id=rec["id"])  # 登记了、还没生成
    specs = sim.inputs(batch.id)
    rows, gen = simulate.generate(specs)
    load_sample(session)  # 一键重置：清表
    assert sim.write(batch.id, specs, rows, gen) == []  # 批次不在了：不回写
    assert simulated(session) == [] and session.exec(select(SimBatch)).all() == []


def test_csv_round_trip_keeps_simulated_mark(client, session):
    import io

    rec = analyze(client)
    client.post("/api/work-items/simulate", json={"analysis_id": rec["id"]})
    csv = client.get("/api/data/export/customers.csv").content
    assert "simulated" in csv.decode("utf-8-sig").splitlines()[0]
    r = client.post("/api/data/import/customers", files={"file": ("x.csv", io.BytesIO(csv), "text/csv")},
                    data={"mode": "replace"})
    assert r.status_code == 200, r.text
    session.expire_all()
    assert len(simulated(session)) == 3


def test_quota_shows_cap_spent_and_this_round_and_flags_over(client, session):
    first = analyze(client)
    q = first["quota"]
    assert q["first_round"] and "仅校验本轮" in q["note"] and not q["warnings"]
    budget = next(x for x in q["lines"] if x["id"] == "budget_wan")
    assert (budget["cap_all"], budget["cap_first"], budget["spent"], budget["this"]) == (60, 18, 0, 9.0)
    # 两次 15 天筛选：各排 3 场活动，第二份并列显示已投入，首轮超出 4 场标红提醒（不拦截）
    session.exec(select(PlanAnalysis)).all()
    analyze(client, "2026-12-03", "screen", days=15)
    big = analyze(client, "2026-12-20", "advance", days=30, budget_wan=100, person_days=200, event_cap=20, deep_cap=20)
    assert big["status"] in ("effective", "diagnostic", "trial")
    lines = {x["id"]: x for x in big["quota"]["lines"]}
    assert lines["budget_wan"]["spent"] >= 9.0 and lines["budget_wan"]["total"] == round(
        lines["budget_wan"]["spent"] + lines["budget_wan"]["this"], 2)


def test_over_quota_is_flagged_not_blocked(client, session):
    rec = analyze(client, budget_wan=100, person_days=100, event_cap=10, deep_cap=10)
    q = rec["quota"]
    ev = next(x for x in q["lines"] if x["id"] == "event_cap")
    assert rec["status"] == "effective"  # 不拦截
    if ev["this"] > 4:
        assert ev["over_first"] and any("首轮额度" in w for w in q["warnings"])


def test_three_round_demo_route(demo_session, monkeypatch):
    """演示路线：11-18 首轮筛选意向 → 12-18 第二轮推进商机（有加码、暂停）→ 01-17 第三轮推动成交，每轮 30 天；
    每轮生效后在行动清单按方案批量生成模拟反馈（模型不可用，走规则模板；抽取失败仍算反馈）。"""
    monkeypatch.setattr(simulate, "is_configured", lambda task="explain": False)
    c = TestClient(create_app())
    got = []
    for day, goal in (("2026-11-18", "screen"), ("2026-12-18", "advance"), ("2027-01-17", "close")):
        r = analyze(c, day, goal)
        assert r["status"] == "effective" and r["resources"]["days"] == 30
        assert r["work_items"]["dispatched"] == len(r["items"]) >= 1
        b = c.post("/api/work-items/simulate", json={"analysis_id": r["id"]}).json()
        assert c.get(f"/api/work-items/simulate/{b['id']}").json()["written"] == len(r["items"])
        got.append((day, [(i["customer_id"], i["action_id"]) for i in r["items"]], r["snapshot"]["review"]))
    assert [len(x[1]) for x in got] == [3, 2, 1]
    assert got[0][1] == [("C09", "R3"), ("C10", "R3"), ("C11", "R3")]
    assert sorted(got[1][1]) == [("C09", "R4"), ("C10", "R4")]
    assert got[2][1] == [("C01", "R2")]
    verdicts = {x["segment_id"]: x["verdict"] for x in got[1][2]["cohorts"]}
    assert got[1][2]["is_review"] and "加码" in verdicts["E02"] and verdicts["E03"] == "暂停"
    cockpit = c.get("/api/cockpit").json()
    assert [r["status"] for r in cockpit["rounds"]] == ["已完成", "已完成", "已完成"]
    assert c.get("/api/analyses/spend").json()["cost_wan"] == 15.0

    from app.ai import agent
    board = c.get("/api/work-items").json()
    nxt = cockpit["next"]["work_items"]
    answer, _ = agent.run_tool(demo_session, "list_pending_verifications", {})
    assert nxt["day"] == board["day"] == answer["判定日"] == "2027-01-24"
    assert nxt["plan_open"] == board["counts"]["by_kind"]["plan"]["open"] == answer["未完成方案动作数"] == 0
    assert nxt["done"] == board["counts"]["done"] == answer["已反馈行动总数"] == 6
    assert board["counts"]["by_kind"]["plan"]["done"] == answer["已反馈方案动作数"] == 6
    assert cockpit["outcome_totals"]["pending"] == 6 and not cockpit["outcome_totals"]["same"]
    early = c.get("/api/work-items?on=2026-11-18").json()
    assert early["counts"]["by_kind"]["plan"]["open"] == 3
    assert all(w["start_date"] <= early["day"] for w in early["rows"] if w["start_date"])
    assert c.get(f"/api/analyses/{r['id']}").json()["work_items"]["day"] == board["day"]


def test_double_click_tracks_original_batch_and_does_not_schedule_again(client, session, monkeypatch):
    rec = analyze(client)
    calls = []

    async def hold(lock, batch_id):
        calls.append(batch_id)

    monkeypatch.setattr(sim, "run", hold)
    path = "/api/work-items/simulate"
    first = client.post(path, json={"analysis_id": rec["id"]}).json()
    second = client.post(path, json={"analysis_id": rec["id"]}).json()
    assert first["id"] == second["id"] and second["state"] == "running" and second["total"] == 3
    assert calls == [first["id"]] and len(client.get(path).json()) == 1


def test_all_skipped_does_not_create_empty_batch(client):
    rec = analyze(client)
    path = "/api/work-items/simulate"
    client.post(path, json={"analysis_id": rec["id"]})
    repeat = client.post(path, json={"analysis_id": rec["id"]}).json()
    assert repeat["state_text"] == "没有生成，全部跳过" and not repeat["id"]
    assert len(repeat["skipped"]) == 3 and len(client.get(path).json()) == 1


def test_first_round_sim_prompt_names_fields_and_provides_exact_follow_up(client, session, monkeypatch):
    import json

    rec = analyze(client)
    items = plan_items(session, rec["id"])
    batch, _ = sim.start(session, item_ids=[items[1].id, items[2].id])
    specs = sim.inputs(batch.id)
    captured = {}

    def fake(task, system, user, schema, check):
        captured.update(system=system, data=json.loads(user))
        rows = [simulate.template_row(simulate.qual.rules(), spec, kind)
                for spec, kind in zip(specs, ["up", "none"])]
        obj = schema.model_validate({"rows": rows})
        captured["errors"] = check(obj)
        return obj, {}

    monkeypatch.setattr(simulate, "is_configured", lambda task: True)
    monkeypatch.setattr(simulate, "chat_json", fake)
    rows, generator = simulate.generate(specs)
    assert not captured["errors"] and generator == "ai"
    assert all(f'"{field}"' in captured["system"] for field in simulate.SimRow.model_fields)
    assert "门店负责人确认同意下一步做培训，由门店负责人对接，培训定于2026-12-24" in str(captured["data"])


def test_interrupted_generation_does_not_lock_plan_after_restart(client, session):
    from app.services import visits

    rec = analyze(client)
    batch, _ = sim.start(session, analysis_id=rec["id"])
    visits.reset_interrupted(session)
    session.refresh(batch)
    assert batch.state == "failed" and "中断" in batch.error
    retry, created = sim.start(session, analysis_id=rec["id"])
    assert created and retry.id != batch.id


def test_simulation_rejects_placeholder_budget_project(monkeypatch):
    spec = {"item_id": 1, "kind": "plan", "action_id": "R4", "customer_id": "C09",
            "segment_id": "E02", "customer_name": "独立数码店", "history": [], "follow_date": "2027-01-24"}
    from app.ai.llm import LlmError

    def placeholder(task, system, user, schema, check):
        obj = schema.model_validate({"rows": [{"item_id": 1, "outcome": "up",
            "known_signal": "门店负责人说培训已完成，拟申报预算，项目为…，周期为2027年",
            "status": "培训完成", "pending_item": "预算跟进"}]})
        if check(obj):
            raise LlmError("模拟两次均留下占位符")
        return obj, {}

    monkeypatch.setattr(simulate, "is_configured", lambda task: True)
    monkeypatch.setattr(simulate, "chat_json", placeholder)
    rows, generator = simulate.generate([spec])
    assert "项目为…" not in simulate.SYSTEM
    assert generator == "template" and "项目为试听体验系统" in rows[0]["known_signal"]
