"""决策驾驶舱：各轮方案、执行结果判定、得分变化、阶段分布、客户得分折线、AI 一句话建议。"""

from datetime import date

from fastapi.testclient import TestClient

from app.api import cockpit as api_cockpit
from app.main import create_app
from sqlmodel import select

from app.models import CustomerVisit, WorkItem
from app.services import cockpit
from tests.test_analysis import done_visit, run


def test_empty_cockpit_has_no_rounds(session):
    c = TestClient(create_app())
    d = c.get("/api/cockpit").json()
    assert d["rounds"] == [] and d["outcome_totals"] == {"up": 0, "same": 0, "none": 0, "neg": 0, "pending": 0}
    assert [s["id"] for s in d["segments"]] == ["E01", "E02", "E03"]
    assert sum(sum(r["counts"].values()) for r in d["stages"]["rows"]) == 19
    assert d["latest_visit"] == "2026-11-18"
    assert len(d["score_lines"]["E02"]) == 6  # 独立数码店 6 家，每家一条线


def item_of(session, cid, aid="R3"):
    return session.exec(select(WorkItem).where(WorkItem.kind == "plan", WorkItem.customer_id == cid,
                                               WorkItem.action_id == aid, WorkItem.inactive_reason == "")).one().id


def test_round_outcomes_and_score_lines(session, monkeypatch):
    monkeypatch.setattr(api_cockpit, "is_configured", lambda task="explain": False)
    c = TestClient(create_app())
    rec = run(c)  # 11-18 筛选意向：R3 → C09、C10、C11
    done_visit(session, "C09", "演示", "E02", day=date(2026, 11, 25), work_item_id=item_of(session, "C09"))
    session.add(CustomerVisit(customer_id="C10", last_contact=date(2026, 11, 26), known_signal="电话未联系上",
                              source="电话", extract_state="done", note="模拟执行数据（第 1 次分析计划）",
                              work_item_id=item_of(session, "C10")))
    # C11 窗内有拜访但没关联这条行动（普通拜访）：不算执行结果
    session.add(CustomerVisit(customer_id="C11", last_contact=date(2026, 11, 27), known_signal="门店负责人说演示已举办",
                              source="访谈记录", extract_state="done"))
    session.commit()
    d = c.get("/api/cockpit").json()
    r = d["rounds"][0]
    assert (r["round"], r["id"], r["status"], r["executed"], r["actions"]) == (1, rec["id"], "部分完成", 2, 3)
    by = {it["customer_id"]: it for it in r["items"]}
    assert by["C09"]["outcome"] == "up" and any("（R3）1→3" in b for b in by["C09"]["basis"])
    assert by["C10"]["outcome"] == "none" and by["C10"]["simulated"]
    assert by["C11"]["outcome"] is None and by["C11"]["outcome_text"] == "未执行"
    assert r["budget_by_segment"] == {"E02": 9.0}
    assert d["outcome_totals"] == {"up": 1, "same": 0, "none": 1, "neg": 0, "pending": 0}
    # 得分变化：C09 上升
    ch = {x["customer_id"]: x for x in d["score_changes"]}
    assert ch["C09"]["delta"] > 0 and ch["C09"]["from_date"] == "2026-11-18" and ch["C09"]["to_date"] == "2026-11-25"
    # 折线：C09 在 11-25 有一个点，写明改了下一步承诺；竖线是分析日期
    c09 = next(x for x in d["score_lines"]["E02"] if x["customer_id"] == "C09")
    pt = c09["points"][-1]
    assert pt["date"] == "2026-11-25" and any("下一步承诺（R3）1→3" in t for t in pt["changes"])
    assert pt["score"] == pt["raw"] * pt["weight"]
    assert d["analysis_dates"] == [{"date": "2026-11-18", "round": 1, "goal_label": "筛选意向"}]
    # 只用之前拜访的截面：11-18 的点不受 11-25 的拜访影响
    assert c09["points"][0]["score"] < pt["score"]
    adv = c.get("/api/cockpit/advice").json()
    assert adv["source"] == "rule" and "第 1 轮" in adv["text"]


def test_weight_at_uses_version_in_effect_on_visit_day():
    hist = [(date.min, {"E01": 1.0}), (date(2026, 11, 20), {"E01": 2.0})]
    assert cockpit.weight_at(hist, date(2026, 11, 19), "E01") == 1.0
    assert cockpit.weight_at(hist, date(2026, 11, 20), "E01") == 2.0
    assert cockpit.weight_at(hist, date(2026, 11, 20), "E09") == 1.0


def test_classify_negative_first():
    names = {d: d for d in "NKMPABDC"}
    before = {"dims": {"N": 1, "B": 0}, "m": {"R3": 1}, "raw": 2}
    after = {"dims": {"N": 2, "B": -1}, "m": {"R3": 1}, "raw": 2}
    assert cockpit.classify(before, after, "R3", [], names)[0] == "neg"
    same = {"dims": {"N": 1, "B": 0}, "m": {"R3": 1}, "raw": 2}
    assert cockpit.classify(before, same, "R3", [], names)[0] == "same"


def test_ai_advice_must_be_grounded(session, monkeypatch):
    monkeypatch.setattr(api_cockpit, "is_configured", lambda task="explain": True)
    monkeypatch.setattr(api_cockpit, "chat_text", lambda *a: "第 7 轮再投 C12。")
    c = TestClient(create_app())
    run(c)
    adv = c.get("/api/cockpit/advice").json()
    assert adv["source"] == "rule" and "C12" in adv["checks"][0]
    monkeypatch.setattr(api_cockpit, "chat_text", lambda *a: "第 1 轮还没有执行结果，先按方案去做。")
    assert c.get("/api/cockpit/advice").json()["source"] == "ai"


def test_same_day_visits_merge_into_one_point(session):
    """同一客户同一天两条拜访：折线只一个点，当天最终得分、拜访次数、相对前一个点的变化合在一起；展开行日期不重复。"""
    c = TestClient(create_app())
    run(c)
    wid = item_of(session, "C09")
    done_visit(session, "C09", "演示", "E02", day=date(2026, 11, 25), work_item_id=wid)
    session.add(CustomerVisit(customer_id="C09", last_contact=date(2026, 11, 25), known_signal="又补了一句",
                              source="电话", extract_state="done", note="模拟执行数据（第 1 次分析计划）",
                              work_item_id=wid))
    session.commit()
    d = c.get("/api/cockpit").json()
    c09 = next(x for x in d["score_lines"]["E02"] if x["customer_id"] == "C09")
    pts = [p for p in c09["points"] if p["date"] == "2026-11-25"]
    assert len(pts) == 1 and pts[0]["visits"] == 2 and pts[0]["simulated"]
    assert any("（R3）1→3" in t for t in pts[0]["changes"])
    item = next(it for it in d["rounds"][0]["items"] if it["customer_id"] == "C09")
    assert item["visit_dates"] == ["2026-11-25"] and item["visits"] == 2
