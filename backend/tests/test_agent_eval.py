from app.evals.agent_eval import numbers_in, subset_match, ungrounded


def test_numbers_ignore_ids_and_list_marks():
    assert numbers_in("1. R3 演示 C09 花 3.0 万，首轮17万") == {"3", "17"}


def test_ungrounded_detects_invented_numbers_and_ids():
    src = '{"首轮占用": "17.0/18", "items": ["R3→C09"]}'
    ug = ungrounded("首轮花了17万，下降33%，另投C12", src)
    assert ug["numbers"] == ["33"] and ug["ids"] == ["C12"]


def test_subset_match():
    actual = {"limits": {"FIRST": {"budget_wan": 12.0, "event_cap": 3}}, "locks": [{"action_id": "R1", "mode": "REQUIRE", "period": "FIRST", "min_count": 1}]}
    assert subset_match({"limits": {"FIRST": {"budget_wan": 12}}}, actual)
    assert subset_match({"locks": [{"action_id": "R1", "mode": "REQUIRE"}]}, actual)
    assert not subset_match({"limits": {"FIRST": {"event_cap": 4}}}, actual)


def test_markdown_list_marks_ignored():
    assert numbers_in("### 1. **证据**\n**2.** 待核\n3、方案花 17 万") == {"17"}


def test_classify_changes_pairs_moves():
    from app.ai.agent import classify_changes

    def it(a, c, p):
        return {"action_id": a, "customer_id": c, "period": p, "action_name": a, "unit_cost_wan": 1}

    d = {
        "removed": [it("R3", "C11", "FIRST"), it("R1", "C04", "LATER"), it("R2", "C04", "FIRST")],
        "added": [it("R3", "C11", "LATER"), it("R1", "C04", "FIRST"), it("R2", "C02", "FIRST")],
    }
    out = classify_changes(d)
    assert out["从首轮推迟到后续60天"] == ["R3 R3→C11（1万）"]
    assert out["从后续60天提前到首轮"] == ["R1 R1→C04（1万）"]
    assert out["首轮取消（B中90天内都不再安排）"] == ["R2 R2→C04（1万）"]
    assert out["首轮新增（A中没有）"] == ["R2 R2→C02（1万）"]
    assert out["后续60天新增（A中没有）"] == ["无"]


def test_period_numbers_always_ok():
    from app.ai.grounding import ungrounded

    assert ungrounded("首轮30天、后续60天、共90天", "{}") == {"numbers": [], "ids": []}


def test_agent_guard_revises_ungrounded_answer(monkeypatch):
    """模型第一次编了数字 → 护栏要求重写 → 第二次通过。"""
    from types import SimpleNamespace

    from app.ai import agent

    replies = iter(["首轮下降33%，涉及C12", "首轮花费见方案"])
    monkeypatch.setattr(agent, "chat", lambda *a, **k: SimpleNamespace(content=next(replies), tool_calls=None))
    evs = list(agent.run_agent(None, [], "首轮怎么样？"))
    kinds = [e["type"] for e in evs]
    assert kinds == ["revising", "answer", "grounding"]
    assert evs[0]["items"] == ["33", "C12"]
    assert evs[1]["content"] == "首轮花费见方案"
    assert evs[2]["ok"] and evs[2]["revised"] == ["33", "C12"]


def test_cases_use_current_tools_and_try_args():
    """评测集只用助手现有的工具；试算参数按 try_analysis 的调用参数比。"""
    import json
    from pathlib import Path

    from app.ai.agent import TOOLS
    from app.evals.agent_eval import score

    names = {t["function"]["name"] for t in TOOLS}
    data = json.loads((Path(__file__).resolve().parents[1] / "data" / "eval" / "agent_cases.json").read_text(encoding="utf-8"))
    for case in data["cases"]:
        assert set(case.get("expect_tools", [])) <= names, case["id"]
        assert set(case.get("expect_tools_any", [])) <= names | set(), case["id"]
        assert "expect_scenario" not in case
    case = next(c for c in data["cases"] if c["id"] == "A01")
    rec = {"tool_calls": [{"name": "try_analysis", "args": {"goal": "screen", "resources": {"budget_wan": 12.0, "event_cap": 3}}}],
           "tool_results": [], "answer": "投向不变。"}
    assert score(case, rec)["checks"]["try"]["ok"]
    rec["tool_calls"][0]["args"]["resources"]["budget_wan"] = 9
    assert not score(case, rec)["checks"]["try"]["ok"]
