"""客群权重：排方案时客户得分 = 八个维度相加 × 客群权重；分级、关卡、行动建议、核实任务排序都不乘权重。"""

import pytest
from fastapi.testclient import TestClient
from sqlmodel import select

from app.main import create_app
from app.models import Segment, SegmentWeight, SegmentWeightLog
from app.services import qualification as qual
from app.services import weights
from app.services.planning import build_input, solve_overrides
from app.services.versions import snapshot_input


def first_items(result):
    return sorted((it["action_id"], it["customer_id"]) for it in result["items"] if it["period"] == "FIRST")


def judged(session):
    """分级结果里与权重无关的部分：阶段、主行动、可预留 / 可锁定、原始分、核实任务及其排序。"""
    a = qual.assess(session)
    out = {}
    for cid, d in a.decisions.items():
        out[cid] = (d.stage, d.kind, d.label, tuple(d.reservable), tuple(d.lockable), d.reserve_action, d.rank,
                    tuple((t["key"], t["priority"], str(t["due_date"])) for t in d.tasks))
    return out


def test_default_weight_is_one_and_inputs_match_old_database(session):
    assert weights.weights(session) == {"E01": 1.0, "E02": 1.0, "E03": 1.0}
    assert session.exec(select(SegmentWeight)).first() is None  # 老库升级：没有权重行，全按 1.0
    before = snapshot_input(build_input(session))
    r = solve_overrides(session)
    assert first_items(r) == [("R2", "C01"), ("R3", "C09"), ("R3", "C10"), ("R3", "C11")]
    assert r["totals"]["first_score"] == 9
    # 显式存一套全 1.0：求解输入（含配对得分和说明文字）与没有权重表时逐字相同，已有草案不会被判为过期
    session.add(SegmentWeight(segment_id="E01", weight=1.0))
    session.commit()
    assert snapshot_input(build_input(session)) == before
    assert "乘客群权重" not in str(before["pair_values"])


def test_weight_multiplies_scores_and_changes_the_pick(session):
    tight = {"limits": {"FIRST": {"budget_wan": 3}}}  # 首轮只够一项
    assert first_items(solve_overrides(session, tight)) == [("R3", "C09")]  # 原始分 C09=3 > C01=2
    weights.save(session, {"E01": 5})
    r = solve_overrides(session, tight)  # 试算场景沿用正式权重
    assert first_items(r) == [("R2", "C01")]  # 2 × 5 = 10 > 3 × 1
    item = next(it for it in r["items"] if it["customer_id"] == "C01")
    assert item["score"] == 10 and "得 2，再乘客群权重 5" in item["basis"][0]
    a = qual.assess(session)
    for c in build_input(session).customers:
        if not c.excluded:
            assert c.score == round(a.decider.rank(a.states[c.id]) * (5 if c.segment_id == "E01" else 1), 3)


def test_weights_do_not_touch_grading_gates_or_task_order(session):
    before = judged(session)
    pairs = set(build_input(session).qualification_pairs)
    tasks = [(t["customer_id"], t["key"], t["priority"]) for t in qual.assess(session).tasks]
    weights.save(session, {"E01": 0.1, "E02": 5, "E03": 2.5})
    session.commit()
    assert judged(session) == before  # 分级等级、关卡、行动建议、核实任务排序不变
    assert set(build_input(session).qualification_pairs) == pairs  # 能不能投（资格）不变
    assert [(t["customer_id"], t["key"], t["priority"]) for t in qual.assess(session).tasks] == tasks
    # 得分正负号不变：原始分 > 0 的配对乘完仍 > 0
    inp = build_input(session)
    assert all(pv.score > 0 for pv in inp.pair_values.values() if pv.basis[0].startswith("已过"))


@pytest.mark.parametrize("bad", [0, -1, 0.05, 5.1, 1.25, "abc", None, float("nan")])
def test_weight_validation(session, bad):
    with pytest.raises(weights.WeightError):
        weights.save(session, {"E01": bad})
    assert session.exec(select(SegmentWeightLog)).first() is None


def test_weight_bounds_and_unknown_segment(session):
    weights.save(session, {"E01": 0.1, "E02": 5, "E03": "2.5"})
    assert weights.weights(session) == {"E01": 0.1, "E02": 5.0, "E03": 2.5}
    with pytest.raises(weights.WeightError):
        weights.save(session, {"E99": 1.0})


def test_new_segment_defaults_to_one(session):
    session.add(Segment(id="E04", name="新客群"))
    session.flush()
    assert weights.weights(session)["E04"] == 1.0


def test_api_save_history_restore_and_approved_plan_kept():
    c = TestClient(create_app())
    with c:
        c.post("/api/sample-data/load")
        sid = c.get("/api/scenarios").json()[0]["id"]
        c.post(f"/api/scenarios/{sid}/solve")
        approved = c.post("/api/analyses", json={"confirm_replace": True, "as_of": "2026-11-18", "goal": "screen"}).json()
        c.post(f"/api/scenarios/{sid}/solve")

        state = c.get("/api/segment-weights").json()
        assert [s["weight"] for s in state["segments"]] == [1.0, 1.0, 1.0] and not state["can_restore"]
        assert c.post("/api/segment-weights/restore").status_code == 400  # 还没有上一版
        assert c.put("/api/segment-weights", json={"weights": {"E01": 6}}).status_code == 400

        saved = c.put("/api/segment-weights", json={"weights": {"E01": 2, "E02": 1}}).json()
        assert saved["changed"] and saved["resolved_scenarios"] >= 1 and saved["can_restore"]
        log = c.get("/api/segment-weights/history").json()[0]
        assert log["changes"] == [{"segment_id": "E01", "name": "数码卖场", "old": 1.0, "new": 2.0}]
        scenario = c.get(f"/api/scenarios/{sid}").json()
        c01 = next(it for it in scenario["result"]["items"] if it["customer_id"] == "C01")
        assert c01["score"] == 4  # 已算过的试算场景立刻按新权重重算

        q = {x["customer_id"]: x for x in c.get("/api/qualification").json()["customers"]}
        assert (q["C01"]["raw_score"], q["C01"]["weight"], q["C01"]["score"]) == (2, 2.0, 4)
        assert q["C09"]["weight"] == 1.0 and q["C09"]["score"] == q["C09"]["raw_score"]

        assert c.get(f"/api/analyses/{approved['id']}").json()["result"] == approved["result"]  # 已生效方案不变

        restored = c.post("/api/segment-weights/restore").json()
        assert [s["weight"] for s in restored["segments"]] == [1.0, 1.0, 1.0]
        assert c.get("/api/segment-weights/history").json()[0]["note"].startswith("恢复上一版")
