"""求解器与关卡：候选只来自客户分级预留关卡，适用对象（org:）和前置动作（done: / chain_done:）都写在关卡里。"""

import pytest

from app.models import Action
from app.rules.qualification import Ctx, Engine, Gates, State, load_config, parse_cond
from app.services import qualification as qual
from app.services.planning import build_input, solve_overrides
from app.solver.engine import ActionIn, CustomerIn, LimitIn, PairValue, SolveInput, all_constraints, compare, solve


def first_usage(result):
    caps = result["usage"]["FIRST"]["caps"]
    return tuple(caps[r]["used"] for r in ("budget_wan", "person_days_cap", "event_cap", "deep_cap"))


def first_items(result):
    return sorted((it["action_id"], it["customer_id"]) for it in result["items"] if it["period"] == "FIRST")


def test_baseline_first_round(session):
    r = solve_overrides(session)
    assert r["feasible"] and not r["violations"]
    assert first_usage(r) == (11.4, 16.0, 3, 1)
    assert first_items(r) == [("R2", "C01"), ("R3", "C09"), ("R3", "C10"), ("R3", "C11")]
    # 首轮客户得分 = 2 + 3 + 2 + 2
    assert {it["customer_id"]: it["score_counted"] for it in r["items"] if it["period"] == "FIRST"} == {
        "C01": 2, "C09": 3, "C10": 2, "C11": 2}
    assert r["totals"]["first_score"] == 9
    assert [s["name"] for s in r["stages"]] == ["首轮客户得分", "后60天客户得分", "花费（万元）"]
    assert not {"first_adv", "strategy", "later_value"} & set(r["totals"])
    assert "later_phase_discount" not in r["params"]
    assert r["reserves"] == []  # 首轮核实预留已去掉
    assert "objective" not in r and "uncovered_segments" not in r


def test_budget_cut_scenario(session):
    r = solve_overrides(session, {"limits": {"FIRST": {"budget_wan": 10}}})
    assert r["feasible"] and not r["violations"]
    assert first_usage(r)[0] <= 10


def test_base_data_has_no_eligibility_or_prerequisite_fields():
    assert not {"eligible_customer_ids", "prerequisite_action_id", "prerequisite_scope"} & set(Action.model_fields)


def test_solver_reads_no_prerequisite_from_base_data(session):
    inp = build_input(session)
    assert {c.source for c in all_constraints(inp)} <= {"limit", "action_cap"}
    assert {c.operator for c in all_constraints(inp)} <= {"sum", "count"}


def test_org_role_gates_decide_who_an_action_applies_to(session):
    a = qual.assess(session)
    g = a.decider.gates
    applies = {aid: sorted(cid for cid, st in a.states.items() if g.applies(aid, st)) for aid in ("R5", "R6")}
    assert applies == {"R5": ["C15"], "R6": ["C16", "C17", "C18", "C19"]}
    for aid in ("R1", "R2", "R3", "R4"):  # 只看客群
        seg = {"R1": "E01", "R2": "E01", "R3": "E02", "R4": "E02"}[aid]
        assert {cid for cid, st in a.states.items() if g.applies(aid, st)} == {
            cid for cid, st in a.states.items() if st.segment_id == seg}
    # 不适用的组合不列入候选，也不算“被挡住”
    blocked = {(b["action_id"], b["customer_id"]) for b in solve_overrides(session)["blocked"]}
    assert ("R5", "C16") not in blocked and ("R6", "C15") not in blocked


def test_new_store_only_needs_membership():
    text = (qual.DATA / "rules.yaml").read_text(encoding="utf-8")
    cfg = load_config(text.replace("members: [C16, C17, C18, C19]", "members: [C16, C17, C18, C19, C20]"))
    eng = Engine(cfg, {"R5": {"segment_id": "E03"}, "R6": {"segment_id": "E03"}})
    g = Gates(eng)
    new = State("C20", "E03")
    assert g.applies("R6", new) and not g.applies("R5", new)
    assert not Gates(Engine(qual.rules(), {"R6": {"segment_id": "E03"}})).applies("R6", new)


def test_prerequisites_are_gate_conditions(session):
    a = qual.assess(session)
    g = a.decider.gates
    c09, c16 = a.states["C09"], a.states["C16"]
    ctx = Ctx(as_of=a.ctx.as_of)
    assert any(x.cond == "done:R3" for x in g.reserve("R4", c09, ctx))
    assert not any(x.cond == "done:R3" for x in g.reserve("R4", c09, Ctx(as_of=a.ctx.as_of, done={("R3", "C09")})))
    assert any(x.cond == "chain_done:R5" for x in g.reserve("R6", c16, ctx))
    # 总部做过说明会，整个连锁的门店都满足前置
    assert not any(x.cond == "chain_done:R5" for x in g.reserve("R6", c16, Ctx(as_of=a.ctx.as_of, done={("R5", "C15")})))
    # 前置未完成的动作不进求解候选
    assert not any(it["action_id"] in ("R4", "R6") for it in solve_overrides(session)["items"])


def test_org_condition_syntax():
    c = parse_cond("org:hq", set(), set())
    assert (c.kind, c.name) == ("org", "hq")
    for bad in ("org:region", "org:hq>=1"):
        with pytest.raises(ValueError):
            parse_cond(bad, set(), set())


def test_total_caps_and_action_caps(session):
    r = solve_overrides(session)
    for ac in r["action_counts"]:
        assert ac["cap"] is None or ac["total"] <= ac["cap"]
    caps = r["usage"]["ALL"]["caps"]
    assert caps["budget_wan"]["used"] <= 60
    assert caps["deep_cap"]["used"] <= 6


def test_lock_forbid_and_require(session):
    r = solve_overrides(session, {"locks": [{"action_id": "R3", "mode": "FORBID", "period": "FIRST"}]})
    assert not any(it["action_id"] == "R3" and it["period"] == "FIRST" for it in r["items"])
    r = solve_overrides(session, {"locks": [{"action_id": "R2", "mode": "REQUIRE", "period": "FIRST"}]})
    assert ("R2", "C01") in first_items(r)


def test_infeasible_lock_reported(session):
    # 没有客户通过 R1 的预留关卡：强制要求 R1 无解
    assert not solve_overrides(session, {"locks": [{"action_id": "R1", "mode": "REQUIRE", "period": "FIRST"}]})["feasible"]
    r = solve_overrides(session, {"locks": [{"action_id": "R2", "mode": "REQUIRE", "period": "FIRST", "customer_id": "C03"}]})
    assert not r["feasible"]


def test_deterministic(session):
    runs = {tuple((it["period"], it["action_id"], it["customer_id"]) for it in solve_overrides(session)["items"]) for _ in range(5)}
    assert len(runs) == 1


# ---------- 客户得分 ----------


def test_score_is_plain_sum_of_eight_dimensions(session):
    """客户得分 = 八个维度等级直接相加，不设权重；「下一步承诺」取这家客户对这个动作的那一项。"""
    a = qual.assess(session)
    assert "ranking_weights" not in type(qual.rules()).model_fields
    inp = build_input(session)
    assert inp.pair_values
    for (aid, cid), pv in inp.pair_values.items():
        st = a.states[cid]
        dims = [st.dim(d, aid) if d == "M" else st.dim(d) for d in a.decider.eng.dims]
        assert len(dims) == 8 and pv.score == sum(dims), (aid, cid)


def _inp(customers, actions, values, budget):
    return SolveInput(
        limits={"FIRST": LimitIn("FIRST", "首轮30天", budget_wan=budget), "ALL": LimitIn("ALL", "90天", budget_wan=budget)},
        actions=[ActionIn(aid, "S", aid, "OTHER", cost, 0) for aid, cost in actions],
        customers=[CustomerIn(cid, "S", 0, hold=hold) for cid, hold in customers],
        pair_values={k: PairValue(score=v) for k, v in values.items()},
        qualification_pairs=list(values),
        time_limit_seconds=2,
    )


def test_customer_counted_once_per_period():
    """A 做两个动作只按得分最高的那个计一次分：钱不堆到一家，宁可投给 B。"""
    inp = _inp([("A", ""), ("B", "")], [("X", 1), ("Y", 1)],
               {("X", "A"): 3, ("Y", "A"): 3, ("X", "B"): 2}, budget=2)
    r = solve(inp)
    first = sorted((it["action_id"], it["customer_id"]) for it in r["items"] if it["period"] == "FIRST")
    assert first in ([("X", "A"), ("X", "B")], [("X", "B"), ("Y", "A")])
    assert r["totals"]["first_score"] == 5
    # 钱够时 A 两个动作都做，但仍只计一次分
    r = solve(_inp([("A", "")], [("X", 1), ("Y", 1)], {("X", "A"): 3, ("Y", "A"): 2}, budget=10))
    a_first = [it for it in r["items"] if it["customer_id"] == "A" and it["period"] == "FIRST"]
    assert sum(it["score_counted"] for it in a_first) == 3 and r["totals"]["first_score"] == 3


def test_score_not_above_zero_is_not_planned():
    inp = _inp([("A", ""), ("B", ""), ("C", "")], [("X", 1)],
               {("X", "A"): 0, ("X", "B"): -1, ("X", "C"): 1}, budget=10)
    r = solve(inp)
    assert [it["customer_id"] for it in r["items"]] == ["C"]
    reasons = {b["customer_id"]: b["reason"] for b in r["blocked"]}
    assert reasons["A"] == reasons["B"] == "证据得分不大于 0，先核实"


def test_hold_customer_is_left_out_even_if_an_action_passes():
    """主行动是归档、暂停、合规阻断的客户整家不进方案，即使某个动作恰好过了过关条件。"""
    inp = _inp([("A", "主行动是「归档」，整家不进方案"), ("B", "")], [("X", 1)],
               {("X", "A"): 5, ("X", "B"): 1}, budget=10)
    r = solve(inp)
    assert [it["customer_id"] for it in r["items"]] == ["B"]
    assert {b["customer_id"]: b["reason"] for b in r["blocked"]}["A"] == "主行动是「归档」，整家不进方案"


@pytest.mark.parametrize("kind", ["归档", "暂停", "合规阻断"])
def test_planning_holds_customers_by_main_action(session, monkeypatch, kind):
    real = qual.assess

    def fake(s, *args, **kw):
        a = real(s, *args, **kw)
        d = a.decisions["C09"]
        assert "R3" in d.reservable  # C09 过了 R3 的过关条件
        d.kind, d.label = kind, f"{kind}：测试"
        return a

    monkeypatch.setattr(qual, "assess", fake)
    r = solve_overrides(session)
    assert not any(it["customer_id"] == "C09" for it in r["items"])
    assert any(b["customer_id"] == "C09" and b["reason"] == f"主行动是「{kind}：测试」，整家不进方案" for b in r["blocked"])


def test_budget_cut_keeps_highest_score_total(session):
    """首轮预算 9 万：去掉一家 2 分、3.0 万的演示，保住 7 分（同分时花钱少的优先，留下 2.4 万的评估）。"""
    base = solve_overrides(session)
    r = solve_overrides(session, {"limits": {"FIRST": {"budget_wan": 9}}})
    assert r["feasible"] and first_usage(r)[0] <= 9
    assert r["totals"]["first_score"] == 7
    assert first_items(r) == [("R2", "C01"), ("R3", "C09"), ("R3", "C10")]
    assert ("R3", "C11", "LATER") in {(it["action_id"], it["customer_id"], it["period"]) for it in r["items"]}
    assert compare(base, r)["score_delta"] == -2


# ---------- 分配配置已下线：只读基础数据和 rules.yaml ----------


def test_solves_without_any_allocation_config(session):
    import importlib.util

    from app.models import Setting

    assert importlib.util.find_spec("app.services.allocation") is None
    assert session.get(Setting, "allocation") is None  # 恢复样例数据不再导入分配配置
    r = solve_overrides(session)
    assert r["feasible"] and first_items(r) == [("R2", "C01"), ("R3", "C09"), ("R3", "C10"), ("R3", "C11")]
    assert {a.id for a in build_input(session).actions} == {"R1", "R2", "R3", "R4", "R5", "R6"}
    assert not {"resources", "constraints", "windows"} & set(SolveInput.__dataclass_fields__)


def test_rules_yaml_rejects_unknown_resource():
    text = (qual.DATA / "rules.yaml").read_text(encoding="utf-8")
    with pytest.raises(ValueError, match="remote_hours"):
        load_config(text + "\ncommitments:\n  cancellation: {remote_hours: 0.2}\n")


def test_old_db_allocation_setting_and_r7_rows_do_not_break_pages(session):
    from fastapi.testclient import TestClient

    from app.main import create_app
    from app.models import LedgerEntry, LedgerState, PlanVersion, Setting

    session.add(Setting(key="allocation", value={"actions": [{"id": "R7", "name": "C15 远程核实采购流程"}],
                                                 "resources": [{"id": "remote_hours", "name": "远程支持小时"}]}))
    session.commit()
    with TestClient(create_app()) as c:
        assert session.get(Setting, "allocation") is None  # 启动时删掉旧库里的分配配置
        sid = c.get("/api/scenarios").json()[0]["id"]
        # 旧库里的已批准方案（只读留档）以及 R7 的锁定、预留和方案项
        sc = c.post(f"/api/scenarios/{sid}/solve").json()
        v = PlanVersion(name="旧库", status="APPROVED", scenario_id=sid, result=sc["result"], approval_reason="旧库")
        session.add(v)
        session.commit()
        old_item = {**v.result["items"][0], "action_id": "R7", "customer_id": "C15", "action_name": "C15 远程核实采购流程"}
        v.result = {**v.result, "items": [*v.result["items"], old_item]}
        v.allocation = {"actions": [{"id": "R7"}]}
        session.add(v)
        for state in (LedgerState.LOCKED, LedgerState.RESERVED):
            session.add(LedgerEntry(version_id=v.id, origin_version_id=v.id, action_id="R7", customer_id="C15",
                                    period="FIRST", state=state, planned={"budget_wan": 0.6, "person_days_cap": 2,
                                                                          "remote_hours": 2}))
        session.commit()
        for url in ("/api/qualification", "/api/qualification/capacity", "/api/qualification/evidence",
                    "/api/ledger", "/api/ledger?all=true", "/api/versions", f"/api/versions/{v.id}",
                    f"/api/versions/compare?a={v.id}&b={v.id}", "/api/tasks", "/api/scenarios",
                    f"/api/scenarios/{sid}", "/api/status", "/api/data/actions"):
            r = c.get(url)
            assert r.status_code == 200, (url, r.text)
        assert any(i["action_id"] == "R7" for i in c.get(f"/api/versions/{v.id}").json()["result"]["items"])
        assert c.post(f"/api/scenarios/{sid}/solve").status_code == 200
        r = solve_overrides(session)
        assert r["feasible"] and not any(i["action_id"] == "R7" for i in r["items"])
