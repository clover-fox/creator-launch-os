"""方案分析 AI 三项：审方案（只标不改、引文逐字核对）、复盘对照原话（进展由规则算）、一句话调方案（只降不升、零派发）。
全部可降级：模型不可用或输出不过校验时退回规则结果。"""

import pytest
from fastapi.testclient import TestClient
from sqlmodel import func, select

from app.ai import plan_ai, simulate
from app.ai.llm import LlmError
from app.main import create_app
from app.models import CustomerVisit, PlanAnalysis, QualEvidence, SegmentWeight, WorkItem


def fake_llm(payload):
    """假模型：按给定 JSON 回答，并像 chat_json 一样过业务校验；不通过就抛 LlmError（等于修复后仍不过）。"""
    def f(task, system, user, schema, extra_check=None):
        obj = schema.model_validate(payload)
        errors = extra_check(obj) if extra_check else []
        if errors:
            raise LlmError("模型输出多次未通过校验：" + "；".join(errors))
        return obj, {}
    return f


@pytest.fixture
def offline(monkeypatch):
    monkeypatch.setattr(plan_ai, "is_configured", lambda task="explain": False)
    monkeypatch.setattr(simulate, "is_configured", lambda task="explain": False)


def online(monkeypatch, payload):
    monkeypatch.setattr(plan_ai, "is_configured", lambda task="explain": True)
    monkeypatch.setattr(plan_ai, "chat_json", fake_llm(payload))


def analyze(c, day="2026-11-18", goal="screen", **extra):
    r = c.post("/api/analyses", json={"confirm_replace": True, "as_of": day, "goal": goal, "resources": {}, **extra})
    assert r.status_code == 200, r.text
    return r.json()


def count(session, model):
    return session.exec(select(func.count()).select_from(model)).one()


# ---------- 审方案 ----------


def test_review_offline_shows_rule_risks_only_for_plan_items(session, offline):
    c = TestClient(create_app())
    rec = analyze(c)
    out = c.get(f"/api/analyses/{rec['id']}/ai-review").json()
    assert out["source"] == "rule" and "AI 没连上" in out["checks"][0]
    pairs = {(i["action_id"], i["customer_id"]) for i in rec["items"]}
    assert out["risks"] and all((r["action_id"], r["customer_id"]) in pairs for r in out["risks"])
    assert {r["kind"] for r in out["risks"]} <= set(plan_ai.RISK_KINDS)
    assert any(r["kind"] == "前置未满足" for r in out["risks"])  # 执行前还差的条件由规则列出


def _evidence_of(session, rec):
    ids = [e["id"] for e in rec["snapshot"]["evidence"]]
    cids = {i["customer_id"] for i in rec["items"]}
    return next(e for e in session.exec(select(QualEvidence).where(QualEvidence.id.in_(ids))).all()
                if e.customer_id in cids and e.kind == "dim" and len(e.quote) >= 6)


def test_review_ai_quote_must_be_verbatim(session, monkeypatch):
    c = TestClient(create_app())
    rec = analyze(c)
    ev = _evidence_of(session, rec)
    aid = next(i["action_id"] for i in rec["items"] if i["customer_id"] == ev.customer_id)
    good = {"action_id": aid, "customer_id": ev.customer_id, "kind": "原话与打分不符", "evidence_id": ev.id,
            "quote": ev.quote[:6], "text": "原话只是表态，撑不起这个等级"}
    online(monkeypatch, {"risks": [good]})
    out = c.get(f"/api/analyses/{rec['id']}/ai-review").json()
    assert out["source"] == "ai" and out["ai_count"] == 1
    assert [r for r in out["risks"] if r["source"] == "ai"][0]["quote"] == ev.quote[:6]
    # 模型把「没问题」也列出来：不算风险
    online(monkeypatch, {"risks": [{**good, "text": "原话符合等级定义，此项无误"}]})
    assert c.get(f"/api/analyses/{rec['id']}/ai-review").json()["ai_count"] == 0
    # 错引：改一个字就不是逐字片段 → 整体降级为规则风险
    online(monkeypatch, {"risks": [{**good, "quote": ev.quote[:5] + "啊"}]})
    out = c.get(f"/api/analyses/{rec['id']}/ai-review").json()
    assert out["source"] == "rule" and all(r["source"] == "rule" for r in out["risks"]) and "规则结果" in out["checks"][0]
    # 方案外的客户、证据编号不属于这家、AI 自己新增前置：都不通过
    for bad in ({**good, "customer_id": "C99"}, {**good, "evidence_id": -1},
                {**good, "kind": "竞品威胁"}, {**good, "text": "预算 999 万"}):
        online(monkeypatch, {"risks": [bad]})
        assert c.get(f"/api/analyses/{rec['id']}/ai-review").json()["source"] == "rule"
    errs = plan_ai.check_risks(plan_ai.AiRisks.model_validate({"risks": [{**good, "kind": "前置未满足"}]}),
                               session.get(PlanAnalysis, rec["id"]), [], plan_ai._evidence(session, rec["snapshot"]), "")
    assert any("不能新增" in e for e in errs)


def test_review_is_read_only(session, monkeypatch):
    c = TestClient(create_app())
    rec = analyze(c)
    before = (count(session, WorkItem), count(session, PlanAnalysis), count(session, QualEvidence))
    online(monkeypatch, {"risks": []})
    assert c.get(f"/api/analyses/{rec['id']}/ai-review").json()["source"] == "ai"
    assert (count(session, WorkItem), count(session, PlanAnalysis), count(session, QualEvidence)) == before


# ---------- 复盘对照原话 ----------


def two_rounds(c, feed=True):
    r1 = analyze(c, "2026-11-18", "screen")
    if feed:
        b = c.post("/api/work-items/simulate", json={"analysis_id": r1["id"]}).json()
        assert c.get(f"/api/work-items/simulate/{b['id']}").json()["written"] == 3
    r2 = analyze(c, "2026-12-18", "advance")
    return r1, r2


def test_review_quotes_offline_lists_quotes_and_rule_progress(demo_session, offline):
    c = TestClient(create_app())
    r1, r2 = two_rounds(c)
    out = c.get(f"/api/analyses/{r2['id']}/review-quotes").json()
    assert out["previous"]["id"] == r1["id"] and out["source"] == "rule"
    assert [(r["customer_id"], r["action_id"]) for r in out["rows"]] == [("C09", "R3"), ("C10", "R3"), ("C11", "R3")]
    assert all(r["fed_back"] and r["quotes"] and r["quotes"][0]["simulated"] for r in out["rows"])
    assert out["unfed"] == []
    # 测试没有模型，模拟反馈抽取失败：有反馈但没抽出证据 → 证据不足（不把证据到期造成的分差算到反馈头上）
    assert all(r["progress"] == "证据不足" for r in out["rows"])
    assert out["is_review"] and {r["cohort_verdict"] for r in out["rows"]} <= {"维持", "建议加码", "加码，可直接执行", "暂停"}
    first = c.get(f"/api/analyses/{r1['id']}/review-quotes").json()
    assert first["previous"] is None and "第一轮" in first["note"]


def test_review_quotes_unfed_and_ai_summary(demo_session, monkeypatch, offline):
    c = TestClient(create_app())
    r1, r2 = two_rounds(c, feed=False)
    out = c.get(f"/api/analyses/{r2['id']}/review-quotes").json()
    assert out["unfed"] == ["R3→C09", "R3→C10", "R3→C11"] and all(r["progress"] == "未反馈" for r in out["rows"])
    # 补一条反馈后，AI 对照说明的引文须逐字出自原话；错引降级为原话列表
    c2 = TestClient(create_app())
    wi = demo_session.exec(select(WorkItem).where(WorkItem.analysis_id == r1["id"], WorkItem.customer_id == "C09")).one()
    r = c2.post(f"/api/work-items/{wi.id}/feedback", json={
        "last_contact": "2026-12-01", "known_signal": "导购主管说试听体验系统试用两周，愿意约下次评估", "source": "一手口头",
        "request_key": "t-1"})
    assert r.status_code == 200, r.text
    r3 = analyze(c2, "2026-12-18", "advance")  # 同日重跑替换，previous 仍是首轮
    online(monkeypatch, {"lines": [{"customer_id": "C09", "action_id": "R3", "quote": "试听体验系统试用两周",
                                    "text": "客户说试用了，规则判定见进展"}]})
    out = c2.get(f"/api/analyses/{r3['id']}/review-quotes").json()
    row = next(x for x in out["rows"] if x["customer_id"] == "C09")
    assert out["source"] == "ai" and row["summary_quote"] == "试听体验系统试用两周" and row["fed_back"]
    online(monkeypatch, {"lines": [{"customer_id": "C09", "action_id": "R3", "quote": "客户已经签约", "text": "成交"}]})
    out = c2.get(f"/api/analyses/{r3['id']}/review-quotes").json()
    assert out["source"] == "rule" and all(x["summary"] == "" for x in out["rows"])
    assert next(x for x in out["rows"] if x["customer_id"] == "C09")["quotes"][0]["text"].startswith("导购主管")


# ---------- 一句话调方案 ----------


def test_adjust_rejects_raising_cap_and_reports_unsupported_zero_dispatch(session, monkeypatch):
    c = TestClient(create_app())
    rec = analyze(c)
    online(monkeypatch, {"goal": "advance", "weights": {"E02": 2.0}, "resources": {"budget_wan": 999, "event_cap": 1},
                         "unsupported": ["多排一些远程支持"]})
    before = (count(session, WorkItem), count(session, PlanAnalysis), count(session, SegmentWeight))
    out = c.post(f"/api/analyses/{rec['id']}/adjust", json={"text": "目标改推进，E02 权重翻倍，预算加到 999 万，活动只办 1 场，多排远程支持"}).json()
    assert out["source"] == "ai"
    assert out["unsupported"] == ["多排一些远程支持"]
    assert any("只能调低" in x and "999" in x for x in out["rejected"])
    assert out["params"] == {"goal": "advance", "weights": {"E02": 2.0}, "resources": {"event_cap": 1}}
    assert out["base"]["goal"] == "screen" and out["trial"]["goal"] == "advance"
    assert out["trial"]["resources"]["budget_wan"] == rec["resources"]["budget_wan"]  # 没被抬高
    assert out["trial"]["weights"]["E02"] == 2.0
    # 零派发：不存记录、不派行动、不改全局权重
    assert (count(session, WorkItem), count(session, PlanAnalysis), count(session, SegmentWeight)) == before
    # 用户点「按调整生成」：走原流程，权重只记在这次快照里
    pending = c.post("/api/analyses", json=out["create"])
    assert pending.status_code == 409 and pending.json()["detail"]["code"] == "need_confirm"
    assert count(session, WorkItem) == before[0]
    made = c.post("/api/analyses", json={**out["create"], "confirm_replace": True}).json()
    assert made["status"] == "effective" and made["snapshot"]["weights_override"] == {"E02": 2.0}
    assert count(session, SegmentWeight) == before[2]


def test_adjust_unknown_goal_segment_and_nothing_to_do(session, monkeypatch):
    c = TestClient(create_app())
    rec = analyze(c)
    online(monkeypatch, {"goal": "win_all", "weights": {"E99": 2.0}, "resources": {"days": 10}, "unsupported": []})
    out = c.post(f"/api/analyses/{rec['id']}/adjust", json={"text": "随便"}).json()
    assert len(out["rejected"]) == 3 and out["trial"] is None and "原方案不变" in out["checks"][-1]


def test_adjust_offline_falls_back_to_form(session, offline):
    c = TestClient(create_app())
    rec = analyze(c)
    out = c.post(f"/api/analyses/{rec['id']}/adjust", json={"text": "预算砍一半"}).json()
    assert out["source"] == "fallback" and out["trial"] is None and "表单" in out["checks"][0]
    # 表单直接调（不用模型）：照样并排试算
    out = c.post(f"/api/analyses/{rec['id']}/adjust", json={"resources": {"event_cap": 1}}).json()
    assert out["source"] == "form" and out["trial"]["resources"]["event_cap"] == 1
    assert len(out["trial"]["items"]) <= len(out["base"]["items"])
    assert out["create"]["resources"]["event_cap"] == 1


def test_adjust_bad_model_output_keeps_original(session, monkeypatch):
    c = TestClient(create_app())
    rec = analyze(c)
    monkeypatch.setattr(plan_ai, "is_configured", lambda task="explain": True)

    def boom(*a, **k):
        raise LlmError("模型调用失败：timeout")
    monkeypatch.setattr(plan_ai, "chat_json", boom)
    out = c.post(f"/api/analyses/{rec['id']}/adjust", json={"text": "预算砍一半"}).json()
    assert out["source"] == "fallback" and out["trial"] is None and "原方案不变" in out["checks"][0]


def test_new_round_defaults_and_unchanged_adjustment(demo_session, offline):
    c = TestClient(create_app())
    assert c.get("/api/analyses/defaults").json()["suggested_date"] == "2026-11-18"
    rec = analyze(c)
    assert c.get("/api/analyses/defaults").json()["suggested_date"] == "2026-12-18"
    adjust = c.post(f"/api/analyses/{rec['id']}/adjust", json={"resources": {"budget_wan": 12}}).json()
    assert adjust["trial"] and not adjust["can_create"] and "一样" in adjust["create_note"]


@pytest.mark.parametrize("gap,stale", [(30, False), (31, True)])
def test_stale_risk_after_thirty_days(session, gap, stale):
    from datetime import timedelta
    rec = analyze(TestClient(create_app()))
    row = session.get(PlanAnalysis, rec["id"])
    cid = rec["items"][0]["customer_id"]
    row.snapshot["cutoff"]["latest"][cid]["last_contact"] = (row.as_of - timedelta(days=gap)).isoformat()
    risks, _ = plan_ai.rule_risks(session, row)
    assert any(r["customer_id"] == cid and "最近一次拜访" in r["text"] for r in risks) == stale


def test_recap_does_not_repeat_model_causation_and_names_scope(demo_session, monkeypatch):
    from tests.test_analysis import done_visit

    c = TestClient(create_app())
    first = analyze(c)
    wi = demo_session.exec(select(WorkItem).where(WorkItem.analysis_id == first["id"],
                                                  WorkItem.customer_id == "C09")).one()
    done_visit(demo_session, "C09", "演示", "E02", work_item_id=wi.id,
               text="门店负责人说演示已完成，拟申报预算")
    second = analyze(c, "2026-12-18", "advance")
    online(monkeypatch, {"lines": [{"customer_id": "C09", "action_id": "R3", "quote": "拟申报预算",
                                    "text": "客户表示拟申报预算，规则判定分数下降，二者一致。"}]})
    out = c.get(f"/api/analyses/{second['id']}/review-quotes").json()
    row = next(r for r in out["rows"] if r["customer_id"] == "C09")
    assert "下一步承诺（R3）" in [e["name"] for e in row["quotes"][0]["evidence"]]
    assert "一致" not in row["summary"] and "拟申报预算" in row["summary"]
    assert row["progress"] in row["summary"] and "R3" in row["summary"]
    assert f"客户分 {row['raw_before']} → {row['raw_after']}" in row["summary"]
    for change in row["changed"]:
        assert change["name"] in row["summary"]


def test_adjust_explicit_exclusion_and_unsupported_increase(session, monkeypatch):
    c = TestClient(create_app())
    rec = analyze(c)
    online(monkeypatch, {"weights": {"E03": 0.1, "E02": 1.5}, "unsupported": ["预算加到50万"]})
    out = c.post(f"/api/analyses/{rec['id']}/adjust",
                 json={"text": "独立数码店权重提到1.5，预算加到50万，别排连锁"}).json()
    assert out["params"]["weights"] == {"E02": 1.5}
    assert any("只能调低" in x and "18" in x for x in out["rejected"])
    assert any("连锁" in x and "排除" in x for x in out["rejected"])
    assert out["trial"]["resources"]["budget_wan"] == 18


def test_model_down_offers_grounded_assistant_and_no_raw_errors(demo_session, offline, monkeypatch):
    import json
    from app.ai import agent, analysis_text
    from app.api import cockpit

    def down(*args, **kwargs):
        raise LlmError("模型调用失败：Error code: 502")

    c = TestClient(create_app())
    _, second = two_rounds(c)
    monkeypatch.setattr(agent, "chat", down)
    for module in (plan_ai, cockpit, analysis_text):
        monkeypatch.setattr(module, "is_configured", lambda *args: True)
        monkeypatch.setattr(module, "chat_json" if module is plan_ai else "chat_text", down)
    base = f"/api/analyses/{second['id']}"
    for result in (c.get(base + "/ai-review"), c.get(base + "/review-quotes"),
                   c.post(base + "/adjust", json={"text": "预算改为10万"}),
                   c.get("/api/cockpit/advice"), c.post(base + "/explain")):
        assert result.status_code == 200 and "Error code" not in result.text and "LlmError" not in result.text
        payload = result.json()
        # 整份方案还含哈希和时间戳，可能碰巧含 502。只检查实际给用户的错误说明。
        checks = payload.get("checks", payload.get("explanation_checks"))
        assert checks and "502" not in str(checks)
    result = c.post("/api/assistant/chat", json={"question": "已反馈多少件？"})
    events = [json.loads(l[6:]) for l in result.text.splitlines() if l.startswith("data: ")]
    assert "502" not in result.text and events[-1]["type"] == "done"
    answer = next(e["content"] for e in events if e["type"] == "answer")
    assert "规则" in answer and "已反馈 3 件" in answer and "2026-12-22" in answer
    assert any(e["type"] == "tool_result" and "已反馈行动总数" in e["content"] for e in events)
