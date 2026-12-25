"""方案分析：按分析日期取只读截面、单阶段求解、分析记录。"""

import json
from datetime import date

from sqlmodel import select

from app.models import CustomerVisit, QualEvidence, QualRun
from app.rules.qualification import Claim, Note
from app.services import qualification as qual

D = date(2026, 11, 18)


def later_visit(s, cid="C03", day=date(2026, 11, 20), fact=date(2026, 11, 15)):
    """D 之后的拜访：引文里写的是更早的日期（事实日期早于 D），证据挂在这次拜访上。"""
    text = "品类采购经理愿意约第二轮评估"
    visit = CustomerVisit(customer_id=cid, last_contact=day, known_signal=text, source="访谈记录",
                          pending_item="下周确认评估日期", status="已约评估", extract_state="done")
    s.add(visit)
    s.flush()
    eng = qual.engine(s)
    note = Note(f"{cid}-later", cid, "访谈记录", fact, text, channel="oral", segment_id="E01")
    claim = Claim("M", 1, text, "品类采购经理", "品类采购经理", action="评估", subject=cid)
    rows = qual.write_note(s, eng, note, [[claim], [claim]], origin="test", visit_id=visit.id)
    s.commit()
    return visit, rows


def test_future_visit_does_not_leak_into_earlier_cutoff(session):
    before = qual.snapshot(qual.assess(session, D, snapshot=True))
    runs = len(session.exec(select(QualRun)).all())
    visit, rows = later_visit(session)
    assert any(r.value for r in rows if r.customer_id == "C03"), "测试数据要真的抽出证据"
    assert all(r.fact_date <= D for r in rows)  # 引文日期早于 D，只靠事实日期挡不住
    a = qual.assess(session, D, snapshot=True)
    assert qual.snapshot(a) == before
    assert visit.id not in a.cutoff["visit_ids"]
    assert a.cutoff["latest"]["C03"]["pending_item"] != "下周确认评估日期"
    assert any("晚于 2026-11-18" in n for n in a.cutoff["notes"])
    # 到了 11-20 才用上
    later = qual.assess(session, date(2026, 11, 20), snapshot=True)
    assert visit.id in later.cutoff["visit_ids"]
    assert later.cutoff["latest"]["C03"]["pending_item"] == "下周确认评估日期"
    assert qual.snapshot(later)["C03"] != before["C03"]
    # 分析只读：不留重算记录
    assert len(session.exec(select(QualRun)).all()) == runs


def test_customer_without_visit_before_cutoff_is_listed_separately(session):
    a = qual.assess(session, date(2026, 11, 10), snapshot=True)
    # C08 最近接触 11-18、C19 是 11-17：截至 11-10 没有合格拜访
    assert {"C08", "C19"} <= set(a.cutoff["without_visit"])
    assert "C08" not in a.states and "C19" not in a.states
    assert "C01" in a.states
    # 证据只来自 ≤ D 的拜访
    used = set(a.cutoff["visit_ids"])
    assert all(r.visit_id is None or r.visit_id in used for r in a.evidence)


def test_undated_and_failed_visits_are_reported(session):
    session.add(CustomerVisit(customer_id="C05", last_contact=None, known_signal="没写日期的一条", source="访谈记录"))
    session.add(CustomerVisit(customer_id="C06", last_contact=date(2026, 11, 16), known_signal="抽取失败的一条",
                              source="访谈记录", extract_state="failed"))
    session.commit()
    notes = qual.assess(session, D, snapshot=True).cutoff["notes"]
    assert any("没填最近接触日期" in n and "C05" in n for n in notes)
    assert any("抽取失败" in n and "C06" in n for n in notes)



# ---------- ② 单阶段求解与三种目标 ----------

from app.services import analysis  # noqa: E402
from app.solver.round import RoundAction, RoundCandidate, RoundInput, solve_round  # noqa: E402


def pairs(result):
    return [(it["action_id"], it["customer_id"]) for it in result["items"]]


def test_three_goals_on_replay_day(session):
    screen = analysis.analyze(session, D, None, "screen")
    assert screen["resources"] == {"days": 30, "budget_wan": 18.0, "person_days": 24.0, "event_cap": 4, "deep_cap": 2}
    assert screen["window"] == {"start": "2026-11-18", "end": "2026-12-17"}
    assert pairs(screen["result"]) == [("R3", "C09"), ("R3", "C10"), ("R3", "C11")]
    assert all(it["notes"] for it in analysis.items_with_info(screen["result"], screen))  # 附核实问题
    assert screen["result"]["unspent"]["reasons"] == ["过关的客户都已排上，没有更多可投的客户"]
    # 只用第一步动作
    assert {c["action_id"] for c in screen["candidates"]} <= {"R1", "R3", "R5"}

    advance = analysis.analyze(session, D, None, "advance")
    assert pairs(advance["result"]) == [("R2", "C01")]
    assert "进下一阶段" in analysis.items_with_info(advance["result"], advance)[0]["notes"][0]
    r4 = next(b for b in advance["blocked"] if b["customer_id"] == "C09" and b["action_id"] == "R4")
    assert r4["reasons"] == ["缺前置：要先有演示（R3）的行动反馈"]

    close = analysis.analyze(session, D, None, "close")
    assert close["result"]["items"] == []
    assert close["empty"]["code"] == "goal_unmet"
    assert "筛选意向" in close["empty"]["suggestion"]


def test_resources_too_small_gives_reason_not_empty_plan(session):
    r = analysis.analyze(session, D, {"budget_wan": 1}, "screen")
    assert r["result"]["items"] == [] and r["empty"]["code"] == "no_room"


def test_hold_and_excluded_customers_are_not_candidates(session):
    r = analysis.analyze(session, D, None, "screen")
    c12 = next(b for b in r["blocked"] if b["customer_id"] == "C12")
    assert "整家不进方案" in c12["reasons"][0]


def round_inp(goal, cands, budget=None, actions=None, **res):
    actions = actions or [RoundAction("A", "甲", "E", "EVENT", 3.0, 1), RoundAction("B", "乙", "E", "EVENT", 2.0, 1)]
    return RoundInput(goal, {"budget_wan": budget, **res}, actions, cands)


def test_spend_fully_is_last_level_then_fixed_order():
    # 得分相同：预算放得下一个，选花得多的
    r = solve_round(round_inp("advance", [RoundCandidate("A", "C2", 2), RoundCandidate("B", "C1", 2)], budget=3))
    assert pairs(r) == [("A", "C2")] and r["stages"][-1]["value"] == 3.0
    # 得分、花费都相同：客户编号靠前的优先
    r = solve_round(round_inp("advance", [RoundCandidate("A", "C2", 2), RoundCandidate("A", "C1", 2)], budget=3))
    assert pairs(r) == [("A", "C1")]
    # 得分优先于花钱
    r = solve_round(round_inp("advance", [RoundCandidate("A", "C2", 2), RoundCandidate("B", "C1", 3)], budget=3))
    assert pairs(r) == [("B", "C1")]
    assert r["unspent"]["amount"] == 1.0 and "预算先用满" in r["unspent"]["reasons"][0]


def test_screen_covers_most_then_prefers_unknown_dims():
    cands = [RoundCandidate("A", "C1", 5, unknown=2), RoundCandidate("B", "C2", 1, unknown=6),
             RoundCandidate("B", "C3", 1, unknown=5)]
    r = solve_round(round_inp("screen", cands, budget=7))
    assert len(r["items"]) == 3  # 先覆盖最多：得分高低不管
    r = solve_round(round_inp("screen", cands, budget=5))
    assert pairs(r) == [("B", "C2"), ("B", "C3")]  # 只能 2 家时取不确定维度多的（6+5 > 2+6）


def test_one_action_per_customer_and_count_cap():
    acts = [RoundAction("A", "甲", "E", "EVENT", 1.0, 1, count_cap=1), RoundAction("B", "乙", "E", "DEEP", 1.0, 1)]
    cands = [RoundCandidate("A", "C1", 3), RoundCandidate("B", "C1", 3), RoundCandidate("A", "C2", 3)]
    r = solve_round(round_inp("advance", cands, budget=10, actions=acts))
    assert len({it["customer_id"] for it in r["items"]}) == len(r["items"]) == 2
    assert sum(it["action_id"] == "A" for it in r["items"]) == 1
    r = solve_round(round_inp("advance", cands, budget=10, actions=acts, deep_cap=0))
    assert pairs(r) == [("A", "C1")]


def test_solve_round_is_deterministic(session):
    a = analysis.analyze(session, D, None, "screen")
    b = analysis.analyze(session, D, None, "screen")
    assert a["result"] == b["result"]


# ---------- ③ 分析记录：存档、重放、对比 ----------

from fastapi.testclient import TestClient  # noqa: E402

from app.main import create_app  # noqa: E402
from app.models import PlanAnalysis, SegmentWeight  # noqa: E402


def client(session):
    return TestClient(create_app())


def run(c, goal="screen", day="2026-11-18", **res):
    r = c.post("/api/analyses", json={"confirm_replace": True, "as_of": day, "goal": goal, "resources": res})
    assert r.status_code == 200, r.text
    return r.json()


def test_record_is_snapshot_and_replays_to_same_hash(session):
    c = client(session)
    d = c.get("/api/analyses/defaults").json()
    assert d["resources"]["budget_wan"] == 18.0 and d["replay_date"] == "2026-11-18"
    rec = run(c)
    assert rec["created_at"] and rec["snapshot"]["weights"]["E02"] == 1.0
    assert rec["snapshot"]["cutoff"]["visit_ids"] and rec["snapshot"]["evidence"]
    assert [(i["action_id"], i["customer_id"]) for i in rec["items"]] == [("R3", "C09"), ("R3", "C10"), ("R3", "C11")]
    assert rec["items"][0]["notes"]
    # 改权重、加晚于 D 的拜访都不改旧记录；GET 不重算
    session.add(SegmentWeight(segment_id="E02", weight=3.0))
    session.commit()
    later_visit(session)
    again = c.get(f"/api/analyses/{rec['id']}").json()
    assert again["result"] == rec["result"] and again["snapshot"] == rec["snapshot"]
    rp = c.post(f"/api/analyses/{rec['id']}/replay").json()
    assert rp["same"] and rp["replay_hash"] == rec["result_hash"]


def test_retire_analysis_operator_preserves_history(session):
    from sqlalchemy import inspect, text

    from app.db import get_engine, init_db

    c = client(session)
    old = run(c)
    engine = get_engine()
    with engine.begin() as conn:
        conn.execute(text("ALTER TABLE plananalysis ADD COLUMN created_by VARCHAR NOT NULL DEFAULT '旧用户'"))
    init_db()
    assert "created_by" not in {col["name"] for col in inspect(engine).get_columns("plananalysis")}
    assert "operator" not in c.app.openapi()["components"]["schemas"]["AnalysisIn"]["properties"]
    history = c.get(f"/api/analyses/{old['id']}").json()
    assert history["created_at"] == old["created_at"]
    assert c.post(f"/api/analyses/{old['id']}/replay").json()["same"]
    new = run(c, day="2026-12-18")
    for row in [history, new, new["previous"]["a"], *c.get("/api/analyses").json()]:
        assert "created_by" not in row


def test_tampered_record_fails_replay(session):
    c = client(session)
    rec = run(c)
    row = session.get(PlanAnalysis, rec["id"])
    row.result = {**row.result, "items": row.result["items"][:1]}
    session.add(row)
    session.commit()
    assert c.post(f"/api/analyses/{rec['id']}/replay").json()["same"] is False


def test_compare_two_records(session):
    c = client(session)
    a = run(c, "screen")
    b = run(c, "advance")
    diff = c.get(f"/api/analyses/compare?a={a['id']}&b={b['id']}").json()
    assert diff["same_goal"] is False and diff["same_rules"] is True and diff["weight_changes"] == []
    assert {(i["action_id"], i["customer_id"]) for i in diff["removed"]} == {("R3", "C09"), ("R3", "C10"), ("R3", "C11")}
    assert [(i["action_id"], i["customer_id"]) for i in diff["added"]] == [("R2", "C01")]
    assert [x["id"] for x in c.get("/api/analyses").json()] == [b["id"], a["id"]]


def test_bad_goal_is_rejected(session):
    c = client(session)
    r = c.post("/api/analyses", json={"confirm_replace": True, "as_of": "2026-11-18", "goal": "x"})
    assert r.status_code == 400


# ---------- ④ 生成即生效、同日替换、M3 判完成、执行期内不重排、复盘暂停 ----------

from datetime import timedelta  # noqa: E402


def done_visit(s, cid, aid_label, segment, day=date(2026, 11, 25), text=None, work_item_id=None):
    """客户明细里的拜访原话证明动作已完成（下一步承诺 M=3）。work_item_id：作为哪条行动的反馈。"""
    text = text or f"门店负责人说{aid_label}已举办，效果不错"
    visit = CustomerVisit(customer_id=cid, last_contact=day, known_signal=text, source="访谈记录", extract_state="done",
                          work_item_id=work_item_id)
    s.add(visit)
    s.flush()
    eng = qual.engine(s)
    note = Note(f"{cid}-done-{day}", cid, "访谈记录", day, text, channel="oral", segment_id=segment)
    claim = Claim("M", 3, text, "门店负责人", "门店负责人", action=aid_label, tense="past", subject=cid,
                  elements={"done": True})
    rows = qual.write_note(s, eng, note, [[claim], [claim]], origin="test", visit_id=visit.id)
    s.commit()
    return rows


def test_m3_in_visit_is_history_done_but_not_prerequisite(session):
    """原话写明已完成（M3）只单列为历史已做、防重排；前置只认已关联的方案动作反馈。"""
    rows = done_visit(session, "C09", "演示", "E02")
    assert any(r.dimension == "M" and r.value == 3 and r.scope_key == "R3" for r in rows)
    day = date(2026, 11, 26)
    a = qual.assess(session, day, snapshot=True)
    assert ("R3", "C09") not in a.ctx.done and "R3|C09" in a.cutoff["history_done"]
    r = analysis.analyze(session, day, None, "advance")
    assert ("R4", "C09") not in {(c["action_id"], c["customer_id"]) for c in r["candidates"]}
    r4 = next(b for b in r["blocked"] if b["customer_id"] == "C09" and b["action_id"] == "R4")
    assert any(x.startswith("缺前置") for x in r4["reasons"])
    # 历史已做的演示不再排
    s = analysis.analyze(session, day, None, "screen")
    c09 = next(b for b in s["blocked"] if b["customer_id"] == "C09")
    assert "历史已做" in c09["reasons"][0]


def test_plan_is_effective_and_same_day_rerun_replaces(session):
    c = client(session)
    first = run(c, "screen")
    assert first["status"] == "effective" and first["status_text"] == "生效"
    second = run(c, "advance")
    assert second["replaces_id"] == first["id"]
    rows = {x["id"]: x for x in c.get("/api/analyses").json()}
    assert rows[first["id"]]["status"] == "replaced" and rows[first["id"]]["replaced_by"] == second["id"]
    spend = c.get("/api/analyses/spend").json()
    assert [p["analysis_id"] for p in spend["plans"]] == [second["id"]] and spend["cost_wan"] == 2.4
    # 空方案只存诊断记录，不生效、不替换
    empty = run(c, "close")
    assert empty["status"] == "diagnostic" and empty["snapshot"]["empty"]["code"] == "goal_unmet"
    assert c.get(f"/api/analyses/{second['id']}").json()["status"] == "effective"


def test_planned_action_not_replanned_until_window_ends(session):
    c = client(session)
    first = run(c, "screen")
    assert first["window_end"] == "2026-12-17"
    mid = analysis.analyze(session, date(2026, 11, 25), None, "screen")
    c09 = next(b for b in mid["blocked"] if b["customer_id"] == "C09" and b["action_id"] == "R3")
    assert "执行期到 12 月 17 日还没结束" in c09["reasons"][0]
    assert mid["result"]["items"] == []
    # 时间窗过了，还没有完成证据，可以再排；复盘判过暂停的客群除外
    later = analysis.analyze(session, date(2026, 12, 18), None, "screen")
    assert not any("执行期" in r for b in later["blocked"] for r in b["reasons"])
    # 第二次分析和上一次生效方案对比
    rec = run(c, "screen", day="2026-11-25")
    assert rec["status"] == "diagnostic" and rec["previous"]["a"]["id"] == first["id"]


def test_review_pause_removes_segment_from_later_analyses(session):
    day = qual.review_day(session)
    assert day == date(2026, 11, 18) + timedelta(days=30)
    r = analysis.analyze(session, day, None, "screen")
    assert r["review"]["is_review"]
    e02 = next(x for x in r["review"]["cohorts"] if x["segment_id"] == "E02")
    assert e02["paused"] and e02["verdict"] == "暂停" and "3/3" in e02["basis"]
    assert "E02" in r["paused_segments"]
    c09 = next(b for b in r["blocked"] if b["customer_id"] == "C09")
    assert c09["reasons"][0].startswith("客群「已暂停」")
    # 复盘日之前只展示，不拿掉
    before = analysis.analyze(session, D, None, "screen")
    assert not before["review"]["is_review"] and not before["paused_segments"]


def test_budget_refusal_only_stops_advance_and_close(session):
    text = "副总经理确认评估2027没有预算"
    eng = qual.engine(session)
    visit = CustomerVisit(customer_id="C01", last_contact=D, known_signal=text, source="访谈记录", extract_state="done")
    session.add(visit)
    session.flush()
    note = Note("C01-b", "C01", "访谈记录", D, text, channel="oral", segment_id="E01")
    claim = Claim("B", -1, text, "副总经理", "副总经理", polarity="negate", elements={"project": "评估", "period": "2027"})
    qual.write_note(session, eng, note, [[claim], [claim]], origin="test", visit_id=visit.id)
    session.commit()
    r = analysis.analyze(session, D, None, "advance")
    c01 = next(b for b in r["blocked"] if b["customer_id"] == "C01")
    assert any("本周期无预算" in x for x in c01["reasons"])


# ---------- ⑥ AI 推荐目标与方案说明：只用快照，数字核对，失败回退 ----------

from app.ai import agent, analysis_text  # noqa: E402


def test_explanation_falls_back_without_ai(session, monkeypatch):
    monkeypatch.setattr(analysis_text, "is_configured", lambda task="explain": False)
    c = client(session)
    rec = run(c)
    out = c.post(f"/api/analyses/{rec['id']}/explain").json()
    assert out["explanation_source"] == "rule" and "R3 独立门店试听会→C09" in out["explanation"]
    assert out["result"] == rec["result"]  # 说明不改方案
    empty = run(c, "close")
    text = c.post(f"/api/analyses/{empty['id']}/explain").json()["explanation"]
    assert "没有出方案" in text and "筛选意向" in text


def test_ai_explanation_must_be_grounded(session, monkeypatch):
    monkeypatch.setattr(analysis_text, "is_configured", lambda task="explain": True)
    monkeypatch.setattr(analysis_text, "chat_text", lambda *a: "投给 C09、C12，花 99 万。")
    c = client(session)
    rec = run(c)
    out = c.post(f"/api/analyses/{rec['id']}/explain").json()
    assert out["explanation_source"] == "rule" and "99" in out["explanation_checks"][0] and "C12" in out["explanation_checks"][0]
    good = run(c)  # 同一天重新分析（替换上一条）
    monkeypatch.setattr(analysis_text, "chat_text", lambda *a: "这次投给 C09、C10、C11 做 R3 演示，花 9.0 万。")
    out = c.post(f"/api/analyses/{good['id']}/explain").json()
    assert out["explanation_source"] == "ai" and out["explanation"].startswith("这次投给")
    # 已有说明不再改写
    monkeypatch.setattr(analysis_text, "chat_text", lambda *a: "另一份")
    assert c.post(f"/api/analyses/{good['id']}/explain").json()["explanation"].startswith("这次投给")


def test_recommend_goal_counts_and_ai_fallback(session, monkeypatch):
    monkeypatch.setattr(analysis_text, "is_configured", lambda task="explain": True)
    monkeypatch.setattr(analysis_text, "chat_text", lambda *a: "建议筛选意向，有 7 家可投。")
    c = client(session)
    r = c.get("/api/analyses/recommend?as_of=2026-11-18&ai=true").json()
    assert r["recommended"] == "screen" and r["counts"]["close"]["customers"] == 0
    assert r["ai_source"] == "rule"  # 7 在数据里找不到出处


def test_agent_tools_use_analysis_records(session):
    c = client(session)
    rec = run(c)
    out, ui = agent.run_tool(session, "get_analysis", {"analysis_id": rec["id"]})
    assert ui == {"analysis_id": rec["id"]} and out["状态"] == "生效"
    trial, _ = agent.run_tool(session, "try_analysis", {"as_of": "2026-11-18", "goal": "screen", "resources": {"budget_wan": 6}})
    assert "不存档" in trial["说明"] and len(trial["方案"]) == 2
    assert len(c.get("/api/analyses").json()) == 1  # 试算不存档
    listed, _ = agent.run_tool(session, "list_analyses", {})
    assert listed["生效方案已投入(万)"] == 9.0


# ---------- ⑦ 导出本次计划执行模拟数据 ----------

import csv as _csv  # noqa: E402
import io  # noqa: E402

from app.ai import extract, simulate  # noqa: E402
from tests.test_visits import model_quoting_note  # noqa: E402


def test_done_quote_without_model_flag_counts_as_m3_and_opens_r4(session):
    """导出的模拟数据「演示已举办」：两次抽取都给 M3、但没填 elements.done，也要认作 R3 完成。"""
    text = "门店负责人说演示已举办，试听体验环节要用；同意下一步做培训，由门店负责人对接，定于2026-12-24"
    day = date(2026, 11, 25)
    visit = CustomerVisit(customer_id="C09", last_contact=day, known_signal=text, source="访谈记录", extract_state="done")
    session.add(visit)
    session.flush()
    eng = qual.engine(session)
    note = Note("C09-sim", "C09", "访谈记录", day, text, channel="oral", segment_id="E02")
    claim = Claim("M", 3, "演示已举办", "门店负责人", "门店负责人", action="演示", tense="past", subject="C09")
    rows = qual.write_note(session, eng, note, [[claim], [claim]], origin="test", visit_id=visit.id)
    session.commit()
    m = next(r for r in rows if r.dimension == "M" and r.scope_key == "R3")
    assert m.value == 3 and not any("缺要素" in c for c in m.checks)
    a = qual.assess(session, date(2026, 11, 26), snapshot=True)
    assert "R3|C09" in a.cutoff["history_done"]  # 认作历史已做（防重排）；前置仍要行动反馈
    # 改期、没举办：没有完成词，不算完成
    no = Claim("M", 3, "演示改期了，还没举办", "门店负责人", "门店负责人", action="演示", tense="past", subject="C10")
    note2 = Note("C10-sim", "C10", "访谈记录", day, "门店负责人说演示改期了，还没举办", channel="oral", segment_id="E02")
    rows2 = qual.write_note(session, eng, note2, [[no], [no]], origin="test")
    assert next(r for r in rows2 if r.dimension == "M").value < 3


def test_refresh_judgements_rewrites_stale_stored_evidence(session):
    text = "门店负责人说演示已举办"
    day = date(2026, 11, 25)
    eng = qual.engine(session)
    note = Note("C10-old", "C10", "访谈记录", day, text, channel="oral", segment_id="E02")
    claim = Claim("M", 3, "演示已举办", "门店负责人", "门店负责人", action="演示", tense="past", subject="C10")
    rows = qual.write_note(session, eng, note, [[claim], [claim]], origin="test")
    session.commit()
    row = next(r for r in rows if r.dimension == "M")
    # 模拟旧版校验存下的结果：降为 1、校验记录写缺要素、摘要是旧的
    row.value, row.checks = 1, ["第 1 次抽取：缺要素 已完成，M3 降为 1"]
    row.extraction = {**row.extraction, "rules_digest": "old"}
    session.add(row)
    session.commit()
    assert qual.refresh_judgements(session) == 1
    session.refresh(row)
    assert row.value == 3 and row.checks == [] and row.extraction["rules_digest"] == qual.rules_digest(eng)
    assert qual.refresh_judgements(session) == 0


# ---------- 修复：本轮资源必填、天数和日期范围 ----------


def test_resources_are_required_hard_caps_and_ranges_checked(session):
    c = client(session)
    base = c.get("/api/analyses/defaults").json()["resources"]
    cases = [({"budget_wan": None}, "预算（万元）必须填写"), ({"person_days": ""}, "必须填写"),
             ({"budget_wan": "abc"}, "要填数字"), ({"event_cap": -1}, "不能是负数"),
             ({"days": 0}, "1 到 365"), ({"days": 366}, "1 到 365"), ({"days": 999999999}, "1 到 365"),
             ({"budget_wan": 9007199254740991}, "最多")]
    for patch, msg in cases:
        r = c.post("/api/analyses", json={"confirm_replace": True, "as_of": "2026-11-18", "goal": "screen", "resources": {**base, **patch}})
        assert r.status_code == 400 and msg in r.json()["detail"], (patch, r.text)
    for day in ("9999-12-31", "2019-12-31", "2101-01-01"):
        r = c.post("/api/analyses", json={"confirm_replace": True, "as_of": day, "goal": "screen", "resources": base})
        assert r.status_code == 400 and "2020-01-01 到 2100-12-31" in r.json()["detail"]
        assert c.get(f"/api/analyses/recommend?as_of={day}").status_code == 400
    assert c.get("/api/analyses").json() == []  # 一条都没存
    ok = c.post("/api/analyses", json={"confirm_replace": True, "as_of": "2100-12-31", "goal": "screen", "resources": {**base, "days": 365}})
    assert ok.status_code == 200


# ---------- 修复：同日替换不影响复盘；暂停按当天复盘判定 ----------


def test_same_day_replaced_plan_not_in_review(session):
    c = client(session)
    adv = run(c, "advance")  # R2 → C01，生效
    s1 = run(c, "screen")    # 同一天：替换上一条
    s2 = run(c, "screen")
    for rec in (s1, s2):
        rv = rec["snapshot"]["review"]
        cost = {x["segment_id"]: x["actual_cost"] for x in rv["cohorts"]}
        assert cost["E01"] == 0 and rv["spend_from"] == [] and "被这次替换的方案不计" in rv["source_text"]
    assert s1["snapshot"]["review"]["cohorts"] == s2["snapshot"]["review"]["cohorts"]
    assert s1["result_hash"] == s2["result_hash"] and adv["id"] != s1["id"]
    # 之前日期生效的方案照常计入，并写明是哪一份
    later = run(c, "advance", day="2026-11-20")
    assert later["snapshot"]["review"]["spend_from"] == [{"id": s2["id"], "as_of": "2026-11-18"}]


def test_pause_follows_review_of_the_day_even_for_diagnostic(session):
    c = client(session)
    rec = run(c, "close", day="2026-12-18")  # 没人过成交门槛：诊断记录
    assert rec["status"] == "diagnostic" and "E02" in rec["snapshot"]["paused_segments"]
    nxt = c.get("/api/cockpit").json()["next"]
    assert nxt["paused_as_of"] == "2026-12-18" and [p["segment_id"] for p in nxt["paused"]] == ["E02"]
    assert nxt["review"]["analysis_id"] == rec["id"] and nxt["review"]["is_review"]
    assert {v["segment_id"]: v["verdict"] for v in nxt["review"]["verdicts"]}["E02"] == "暂停"


# ---------- 修复：空方案的原因、建议、AI 说明和事实一致 ----------


def test_empty_plan_reasons_match_facts(session, monkeypatch):
    monkeypatch.setattr(analysis_text, "is_configured", lambda task="explain": False)
    c = client(session)
    zero = c.post("/api/analyses", json={"confirm_replace": True,
        "as_of": "2026-11-18", "goal": "screen",
        "resources": {"days": 30, "budget_wan": 0, "person_days": 0, "event_cap": 0, "deep_cap": 0}}).json()
    e = zero["snapshot"]["empty"]
    assert e["code"] == "no_room" and "填的是 0" in e["text"] and "先把本阶段资源补上" in e["suggestion"]
    assert "换成" not in e["suggestion"]
    early = c.post("/api/analyses", json={"confirm_replace": True, "as_of": "2020-01-01", "goal": "screen", "resources": {}}).json()
    assert early["snapshot"]["empty"]["code"] == "no_visits" and "没有可投的客户" in early["snapshot"]["empty"]["text"]
    assert "都已排上" not in json.dumps(early["result"], ensure_ascii=False)
    text = c.post(f"/api/analyses/{early['id']}/explain").json()["explanation"]
    assert "没有任何拜访记录" in text and "都已排上" not in text
    close = run(c, "close")
    assert "没有可投的客户" in close["snapshot"]["empty"]["text"]


def test_ai_text_contradicting_page_falls_back(session, monkeypatch):
    monkeypatch.setattr(analysis_text, "is_configured", lambda task="explain": True)
    monkeypatch.setattr(analysis_text, "chat_text", lambda *a: "建议筛选意向，促成成交不可选。目标由人来选。")
    c = client(session)
    assert c.get("/api/analyses/recommend?as_of=2026-11-18&ai=true").json()["ai_source"] == "rule"
    early = c.post("/api/analyses", json={"confirm_replace": True, "as_of": "2020-01-01", "goal": "screen", "resources": {}}).json()
    monkeypatch.setattr(analysis_text, "chat_text", lambda *a: "过关的客户都已排上。")
    out = c.post(f"/api/analyses/{early['id']}/explain").json()
    assert out["explanation_source"] == "rule" and "事实不符" in out["explanation_checks"][0]


# ---------- 修复：时间窗和其他日期的生效方案重叠 → 只存试算 ----------


def _spend(c):
    return c.get("/api/analyses/spend").json()


def test_overlapping_window_is_trial_in_any_order(session):
    c = client(session)
    later = run(c, "advance", day="2026-11-19")  # C01 R2，时间窗 11-19 至 12-18
    assert later["status"] == "effective"
    before = _spend(c)
    back = run(c, "advance", day="2026-11-18")  # 倒序补跑：11-18 至 12-17 和上一份重叠
    assert back["status"] == "trial" and back["status_text"].startswith("试算")
    conf = back["snapshot"]["conflict"][0]
    assert (conf["analysis_id"], conf["overlap_start"], conf["overlap_end"], conf["overlap_days"]) == (
        later["id"], "2026-11-19", "2026-12-17", 29)
    assert _spend(c) == before  # 不计投入
    assert session.get(PlanAnalysis, later["id"]).status == "effective"  # 不替换别的方案
    assert c.post("/api/work-items/simulate", json={"analysis_id": back["id"]}).status_code == 400  # 试算不能模拟反馈
    assert [r["id"] for r in c.get("/api/cockpit").json()["rounds"]] == [later["id"]]
    text = c.post(f"/api/analyses/{back['id']}/explain").json()["explanation"]
    assert "只存为试算" in text and "2026-11-19 至 2026-12-17" in text
    # 正序：11-25 也和 11-19 的重叠；12-19 起不重叠，正常生效
    assert run(c, "screen", day="2026-11-25")["status"] == "trial"
    assert run(c, "advance", day="2026-12-19")["status"] in ("effective", "diagnostic")


def test_same_day_rerun_still_replaces_without_conflict(session):
    c = client(session)
    a = run(c, "screen")
    b = run(c, "screen")
    assert b["status"] == "effective" and b["replaces_id"] == a["id"] and "conflict" not in b["snapshot"]


# ---------- 模拟执行数据的「同意下一步」要能稳定过 M2 校验 ----------


def test_simulated_next_step_sentence_passes_m2_and_negation_does_not(session, monkeypatch):
    from app.ai import simulate as sim

    spec = {"item_id": 1, "kind": "plan", "customer_id": "C09", "segment_id": "E02", "action_id": "R3",
            "follow_date": "2026-12-24"}
    signal = sim.template_row(qual.rules(), spec, "up")["known_signal"]
    quote = signal.split("；", 1)[1]
    assert quote.startswith("门店负责人确认同意下一步做培训，由门店负责人对接，培训定于")
    eng = qual.engine(session)
    note = Note("sim", "C09", "访谈记录", date(2026, 11, 25), signal, channel="oral", segment_id="E02")

    def m2(q, accept=True):
        el = {"contact": "门店负责人", "date": q[-10:]}
        if accept:
            el["accept"] = True
        cl = Claim("M", 2, q, "门店负责人", "门店负责人", action="培训", tense="planned", subject="C09", elements=el)
        return eng.validate(note, cl)

    assert m2(quote)[0] == 2
    assert m2(quote, accept=False)[0] < 2  # 模型没判同意：照旧判低
    neg = "门店负责人不同意下一步做培训，由门店负责人对接，培训定于2026-12-24"
    note2 = Note("neg", "C09", "访谈记录", date(2026, 11, 25), neg, channel="oral", segment_id="E02")
    cl = Claim("M", 2, neg, "门店负责人", "门店负责人", action="培训", tense="planned", subject="C09",
               elements={"accept": True, "contact": "门店负责人", "date": "2026-12-24"})
    assert eng.validate(note2, cl)[0] < 2  # 「不同意」里虽有「同意」，不算客户同意


def test_extract_prompt_explains_elements(session, monkeypatch):
    from app.ai import extract

    seen = {}

    def fake(task, system, user, schema, *a, **k):
        seen["user"] = user
        return schema(claims=[]), {}

    monkeypatch.setattr(extract, "chat_json", fake)
    from app.models import Customer
    extract.extraction_runs(qual.engine(session), session.get(Customer, "C09"), "门店负责人确认同意", date(2026, 11, 25), "oral")
    assert "客户明确同意" in seen["user"] and "确认" in seen["user"]


def test_same_day_rerun_with_longer_window_overlapping_is_trial(session):
    c = client(session)
    base = c.get("/api/analyses/defaults").json()["resources"]
    first = run(c, "screen", **{**base, "days": 10})                     # 11-18 至 11-27
    other = run(c, "advance", day="2026-12-01", **{**base, "days": 10})  # 12-01 至 12-10，不重叠
    assert first["status"] == "effective" and other["status"] == "effective"
    again = run(c, "screen", **{**base, "days": 30})                     # 同一天重跑，时间窗拉长到 12-17，和 12-01 那份重叠
    assert again["status"] == "trial" and again["snapshot"]["conflict"][0]["analysis_id"] == other["id"]
    assert session.get(PlanAnalysis, first["id"]).status == "effective"  # 原方案不被替换




def test_fractional_caps_and_invalid_numbers_are_rejected(session):
    c = TestClient(create_app())
    for key, value, message in (("days", 2.5, "整数"), ("event_cap", 1.5, "整数"),
                                ("deep_cap", 1.5, "整数"), ("budget_wan", "NaN", "数字")):
        r = c.post("/api/analyses", json={"as_of": "2026-11-18", "goal": "screen", "resources": {key: value}})
        assert r.status_code == 400 and message in r.json()["detail"]
