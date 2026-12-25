"""以 2026-11-18 为业务时钟，离线验收客户分级到求解和资源账。"""

import re
from collections import Counter
from datetime import date

import pytest
from fastapi.testclient import TestClient
from sqlmodel import select

from app.ai import extract
from app.main import create_app
from app.models import QualEvidence, QualRun
from app.rules.qualification import Claim, Note, capacity
from app.services import qualification as qual
from app.services.planning import solve_overrides
@pytest.fixture
def qualified(session):
    return session


# 各行按定稿第 9 节的 N、K、M、P、A、B、D、C 顺序。
EXPECTED = {
    "C01": ((0, 1, 1, 0, 0, 0, 0, 0), "S1", "加码", "R2", "K2+M2 N2 device_use1 sales"),
    "C02": ((0, 1, 0, 0, 0, 0, 0, 0), "S1", "核实", None, "M1 N2 K2 sales"),
    "C03": ((0, 0, 1, 0, 0, 0, 0, 0), "S1", "核实", None, "K2 sales"),
    "C04": ((0, 1, 1, 0, 0, 0, 0, 0), "S1", "核实", None, "M1 N2 K2 sales"),
    "C05": ((0, 0, 1, 0, 0, 0, 0, 0), "S1", "核实", None, "K2 sales"),
    "C06": ((0, 0, 1, 0, 0, 0, 0, 0), "S1", "维持", None, "sales"),
    "C07": ((0, 0, 0, 0, 0, 0, 0, 0), "S0", "维持", None, "contact_log contact_log"),
    "C08": ((0, 0, 0, 0, 0, 0, 0, -1), "S0", "核实", None, "C1 sales"),
    "C09": ((2, 0, 1, 0, 0, 0, 0, 0), "S2", "加码", "R3", "K2+M2 N3 A2 sales"),
    "C10": ((1, 0, 1, 0, 0, 0, 0, 0), "S1", "加码", "R3", "K2+M2 N2 N3 sales"),
    "C11": ((1, 0, 1, 0, 0, 0, 0, 0), "S1", "加码", "R3", "K2+M2 N2 N3 D2 sales"),
    "C12": ((1, 0, 0, 0, 0, 0, 0, 0), "S1", "暂停", None, "M1 N2 sales"),
    "C13": ((1, 0, 0, 0, 0, 0, 0, 0), "S1", "核实", None, "N2"),
    "C14": ((1, 0, 0, 0, 0, 0, 1, 0), "S1", "核实", None, "M1 N2 sales"),
    # R7 已去掉：C15 不再预留，按规则判核实，问一手联系人、总部采购流程和门店授权
    "C15": ((0, 0, 0, 0, 1, 0, 0, 0), "S1", "核实", None, "K2 sales shared"),
    "C16": ((0, 0, 3, 0, 0, 0, 0, 0), "S1", "核实", None, "N2 shared_ref sales"),
    "C17": ((0, 0, 3, 0, 0, 0, 0, 0), "S1", "核实", None, "N2 shared_ref sales"),
    "C18": ((0, 1, 1, 0, 0, 0, 0, 0), "S1", "维持", None, "N2 shared_ref"),
    "C19": ((0, 0, 0, 0, 0, 0, 0, 0), "S0", "维持", None, "contact_log contact_log"),
}


def usage(result):
    caps = result["usage"]["FIRST"]["caps"]
    return tuple(caps[r]["used"] for r in ("budget_wan", "person_days_cap", "event_cap", "deep_cap"))


def move_clock(c, day):
    result = c.put("/api/qualification/replay-clock", json={"as_of": day})
    assert result.status_code == 200, result.text


def persist(s, cid, segment, text, *claims):
    a = qual.engine(s)
    day = qual.clock(s)
    note = Note(f"{cid}-{text}", cid, "直接答复", day, text, channel="written", segment_id=segment)
    rows = qual.write_note(s, a, note, [list(claims), list(claims)], origin="test")
    qual.recompute(s, "来源证据变更")
    s.commit()
    return rows


def add_visit(c, cid, text, *, source="邮件", day="2026-11-18"):
    """在客户明细给客户新增一次拜访；保存后后台抽取（TestClient 等后台任务跑完才返回）。返回这一行。"""
    r = c.post("/api/data/visits", json={"id": cid, "last_contact": day, "known_signal": text, "source": source})
    assert r.status_code == 200, r.text
    return visit_row(c, r.json()["visit_id"])


def visit_row(c, vid):
    return next(v for v in c.get("/api/data/visits").json() if v["visit_id"] == vid)


def test_19_customer_replay(qualified):
    c = TestClient(create_app())
    data = c.get("/api/qualification").json()
    assert data["as_of"] == "2026-11-18"
    assert len(data["customers"]) == 19
    for row in data["customers"]:
        expected = EXPECTED[row["customer_id"]]
        assert tuple(row["dimensions"][d]["value"] for d in "NKMPABDC") == expected[0]
        assert (row["stage"], row["kind"], row["reserve_action"]) == expected[1:4]
        assert Counter(t["key"] for t in row["tasks"]) == Counter(expected[4].split()), row["customer_id"]
        assert all(t["ask_role"] and t["team"] and t["due_date"] for t in row["tasks"])
    a = qual.assess(qualified)
    assert a.tasks[0]["customer_id"] == "C15" and a.tasks[0]["key"] == "shared"
    assert sum(t["key"] == "shared" and t["dispatch"] for t in a.tasks) == 1


def test_evidence_view_localizes_new_and_stored_checks(qualified):
    c = TestClient(create_app())
    url = "/api/qualification/evidence?customer_id=C08"
    current = c.get(url).json()[0]
    assert current["level_label"] == "竞争与限制 · 竞品接触或二手线索"
    labels = {row["level_label"] for row in c.get("/api/qualification/evidence").json()}
    assert "关键人角色 · 未知" in labels and not any(re.fullmatch(r"[A-Z]-?\d", x) for x in labels)
    assert "第 1 次抽取：缺要素 无排他，C-2 降为 -1" in current["checks"]

    saved = qualified.get(QualEvidence, current["id"])
    saved.checks = [
        "第 1 次抽取：缺要素 nonexclusive、end_date，C-2 降为 -1",
        "第 2 次抽取：时态不符（planned），M3 不成立",
        "引文「nonexclusive」不是原文中同一主体的连续句子，记 0",
    ]
    qualified.add(saved)
    qualified.commit()
    assert c.get(url).json()[0]["checks"] == [
        "第 1 次抽取：缺要素 无排他、限制结束日期，C-2 降为 -1",
        "第 2 次抽取：时态不符（计划中），M3 不成立",
        "引文「nonexclusive」不是原文中同一主体的连续句子，记 0",
    ]


def test_ranking_breaks_same_action_ties_without_overriding_gates(qualified):
    r = solve_overrides(qualified, {"actions": {"R3": {"count_cap": 1}}})
    demos = [i["customer_id"] for i in r["items"] if i["action_id"] == "R3"]
    assert demos == ["C09"]
    forced = {"locks": [{"action_id": "R1", "customer_id": "C04", "mode": "REQUIRE"}]}
    assert not solve_overrides(qualified, forced)["feasible"]


def test_rules_conservative_validation_and_scope(qualified):
    eng = qual.engine(qualified)
    day = qual.clock(qualified)
    text = "品类采购经理确认由我负责评估，双方同意由品类采购经理对接，定于2026-11-22"
    note = Note("test", "C01", "会议纪要", day, text, segment_id="E01")
    claim = Claim("M", 2, text, "品类采购经理", "品类采购经理", action="评估", tense="planned",
                  elements={"accept": "同意", "contact": "品类采购经理", "date": "2026-11-22"})
    assert eng.judge_note(note, [[claim]])[0].value == 1
    row = eng.judge_note(note, [[claim], [claim]])[0]
    assert (row.value, row.key, row.agreed_date) == (2, "R2", date(2026, 11, 22))
    assert eng.validate(note, Claim(**{**vars(claim), "action": "工作坊"}))[0] == 0
    assert eng.validate(note, Claim(**{**vars(claim), "subject": "C05"}))[0] == 0
    assert eng.validate(note, Claim(**{**vars(claim), "quote": "负责评估……定于2026-11-22"}))[0] == 0
    assert eng.validate(note, Claim(**{**vars(claim), "reported": True}))[0:4:3] == (1, "二手")
    assert eng.combine("C", [-3, -2])[0] == -2 and eng.combine("P", [1, -1])[0] == 0
    n3 = Claim("N", 3, "试听体验流程需求", "门店负责人", "门店负责人", elements={"scene": "试听体验"})
    assert eng.validate(Note("n3", "C01", "访谈", day, n3.quote), n3)[0] == 2


def test_authorization_only_inherits_explicit_covered_store(qualified):
    text = "总部对接人同意 C16 培训"
    persist(qualified, "C15", "E03", text,
            Claim("A", 2, text, "总部对接人", "总部对接人", subject="C15",
                  elements={"specific_action": "培训"}, covers=["C16", "C17"]))
    a = qual.assess(qualified)
    assert [a.states[cid].dim("A") for cid in ("C16", "C17", "C18")] == [2, 0, 0]


def test_effective_plan_and_withdrawal_blocks_resources(qualified):
    """方案分析生成即生效；之后降级让生效方案里的动作过不了关，驾驶舱记被阻断的资源。旧的版本、资源账接口只读。"""
    c = TestClient(create_app())
    rec = c.post("/api/analyses", json={"confirm_replace": True, "as_of": "2026-11-18", "goal": "advance"}).json()
    assert rec["status"] == "effective" and [(i["action_id"], i["customer_id"]) for i in rec["items"]] == [("R2", "C01")]
    assert c.get("/api/analyses/spend").json()["cost_wan"] == 2.4
    row = qualified.exec(select(QualEvidence).where(QualEvidence.customer_id == "C01", QualEvidence.dimension == "M")).one()
    withdrawn = c.post(f"/api/qualification/evidence/{row.id}/withdraw", json={"reason": "客户撤回评估意向"})
    assert withdrawn.status_code == 200 and withdrawn.json()["status"] == "WITHDRAWN"
    after = c.get("/api/qualification").json()
    assert after["dashboard"]["blocked"]["budget_wan"] == 2.4
    assert c.post("/api/versions", json={"scenario_id": 1}).status_code == 410
    assert c.put("/api/ledger/1", json={"state": "LOCKED"}).status_code == 410
    assert c.get("/api/ledger").status_code == 200


R2_AGREED = "品类采购经理确认由我负责评估，试听体验流程要用，评估仅访谈、不涉及器械操作；双方同意由品类采购经理对接，定于2026-11-20"


def confirm_r2(qualified, c):
    """C01 的旗舰卖场试销辅导（R2）补齐锁定条件（双方约定 11-20）。"""
    text = R2_AGREED
    persist(qualified, "C01", "E01", text,
            Claim("K", 2, text, "品类采购经理", "品类采购经理", elements={"self_responsible": True}),
            Claim("N", 2, text, "品类采购经理", "品类采购经理", elements={"scene": "试听体验"}),
            Claim(kind="fact", name="device_use", value=-1, quote=text, speaker="品类采购经理", role="品类采购经理"),
            Claim("M", 2, text, "品类采购经理", "品类采购经理", action="评估", tense="planned",
                  elements={"accept": "同意", "contact": "品类采购经理", "date": "2026-11-20"}))


def test_m2_backfill_keeps_m2_until_window_ends(qualified):
    c = TestClient(create_app())
    confirm_r2(qualified, c)
    move_clock(c, "2026-11-22")
    a = qual.assess(qualified)
    # 约定日后补录期内 M 保持 2，但不能用于新的锁定
    assert a.states["C01"].dim("M", "R2") == 2 and a.states["C01"].m_backfill["R2"] == date(2026, 11, 23)
    assert not a.decider.gates.can_lock("R2", a.states["C01"], a.ctx)


def test_r5_no_longer_requires_r7(qualified):
    # R7 已去掉：说明会的预留条件只剩 org:hq、K≥2、P≥1，不用先做远程核实
    reserve = qual.rules().actions["R5"].reserve
    assert reserve == ["org:hq", "K>=2", "P>=1"] and "R7" not in qual.rules().actions
    assert "R5" not in qual.assess(qualified).decisions["C15"].reservable
    text = "总部对接人确认由我负责说明会采购流程，采购科是归口"
    persist(qualified, "C15", "E03", text,
            Claim("K", 2, text, "总部对接人", "总部对接人", elements={"self_responsible": True}),
            Claim("P", 1, text, "总部对接人", "总部对接人", elements={"dept": "采购科"}))
    assert "R5" in qual.assess(qualified).decisions["C15"].reservable
    for removed, expected in [
        (["C10"], (12.2, 17, 3, 1)),
        (["C11"], (12.2, 17, 3, 1)),
        (["C10", "C11"], (9.2, 13, 2, 1)),
        (["C01"], (12.8, 17, 4, 0)),
    ]:
        locks = [{"action_id": "R5", "mode": "REQUIRE", "period": "FIRST"}]
        locks += [{"action_id": "R2" if cid == "C01" else "R3", "mode": "FORBID", "customer_id": cid}
                  for cid in removed]
        r = solve_overrides(qualified, {"locks": locks})
        assert r["feasible"], r
        assert usage(r) == expected
    locks = [{"action_id": aid, "mode": "REQUIRE", "period": "FIRST", "min_count": count}
             for aid, count in (("R2", 1), ("R3", 3), ("R5", 1))]
    assert usage(solve_overrides(qualified, {"locks": locks})) == (15.2, 21, 4, 1)
    assert not solve_overrides(qualified, {"locks": locks, "limits": {"FIRST": {"person_days_cap": 20}}})["feasible"]


def test_capacity_and_cohort_pause_boundary(qualified):
    a = qual.assess(qualified)
    actions = [{"id": aid, **meta, "verify_action": a.eng.cfg.actions[aid].verify_action}
               for aid, meta in a.eng.catalog.items()]
    result = capacity(actions, {"R2": 1, "R3": 3}, 60.0, 12.0, 0.5)
    assert (result["full_core"], result["full_all"], result["allocable"]) == (39.8, 39.8, 48.0)
    assert result["by_segment"] == {"E01": 12.0, "E02": 3.6, "E03": 12.8}
    assert a.cohorts["E02"]["paused"] and not a.ctx.paused_actions
    c = TestClient(create_app())
    move_clock(c, "2026-12-18")
    a = qual.assess(qualified)
    assert set(a.ctx.paused_actions) == {"R3", "R4"}
    assert a.cohorts["E03"]["enrolled"] == 1 and a.cohorts["E02"]["cost_per_achieved"] is None
    review = c.post("/api/analyses", json={"confirm_replace": True, "as_of": "2026-12-18", "goal": "screen"})
    assert review.status_code == 200, review.text
    assert review.json()["snapshot"]["review"]["cohorts"][0]["segment_id"] == "E02"


def test_no_response_uses_contacts_and_stays_archived(qualified):
    c = TestClient(create_app())
    for day in ("2026-11-22", "2026-11-29"):
        move_clock(c, day)
        r = c.post("/api/qualification/contacts", json={"customer_id": "C07", "on_date": day,
                                                        "channel": "电话", "person": "门店", "outcome": "no_answer"})
        assert r.status_code == 200
    assert qual.assess(qualified).decisions["C07"].kind == "归档"
    move_clock(c, "2027-01-29")
    r = c.get("/api/qualification").json()
    assert next(d for d in r["customers"] if d["customer_id"] == "C07")["kind"] == "归档"
    for _ in range(2):
        tasks = c.get("/api/tasks").json()
        assert sum(t["question"] == "核实是否有新的客户回应" for t in tasks) == 1
        c.get("/api/qualification")
    c.post("/api/qualification/contacts", json={"customer_id": "C07", "on_date": "2027-01-29",
                                                "channel": "邮件", "person": "门店", "outcome": "answered"})
    assert qual.assess(qualified).decisions["C07"].kind != "归档"


def test_ai_calls_are_independent_get_raw_text_and_auto_activate(qualified, monkeypatch):
    requests = []

    def model(task, system, user, schema):
        requests.append((task, system, user))
        return schema.model_validate({"claims": [{"dim": "M", "value": 1, "quote": "同意评估", "subject": "C01",
                                                   "action": "评估", "speaker": "品类采购经理", "role": "品类采购经理"}]}), {}

    monkeypatch.setattr(extract, "chat_json", model)
    c = TestClient(create_app())
    before = len(qualified.exec(select(QualRun)).all())
    raw = "品类采购经理赵五（13812345678，tang@example.net）同意评估"
    data = add_visit(c, "C01", raw)
    assert len(requests) == 2 and requests[0] == requests[1]
    # 模型拿到的是纪要原文：姓名、手机号、邮箱都不遮盖
    assert requests[0][2].endswith("请抽取以下纪要：\n" + raw)
    assert data["extract_state"] == "done"
    assert data["evidence"][0]["value"] == 1 and data["evidence"][0]["status"] == "ACTIVE"
    assert data["evidence"][0]["source_grade"] == "一手书面"
    assert len(qualified.exec(select(QualRun)).all()) > before


# ---------- 复盘修改：冲突、预算、AI 更正、只读 GET、拒绝动作、补录期 ----------


def judged(value, day, *, authority=1, corrects=False, agreed=None, dim="N", key="", grade="一手口头"):
    from datetime import timedelta

    from app.rules.qualification import Judged

    return Judged("n", "C10", dim, key, value, [], [], grade, day, day + timedelta(days=60), authority,
                  corrects=corrects, agreed_date=agreed)


def test_same_day_statements_take_more_specific_unless_opposed(qualified):
    eng = qual.engine(qualified)
    d1 = date(2026, 11, 18)
    # 同一天、同等权限、方向一致：取更具体（绝对值大）的，不写冲突
    assert eng.resolve([judged(1, d1, dim="M"), judged(2, d1, dim="M", agreed=date(2026, 11, 25))])[0::2] == (2, "")
    assert eng.resolve([judged(1, d1), judged(2, d1)])[0::2] == (2, "")
    assert eng.resolve([judged(-1, d1, dim="C"), judged(-2, d1, dim="C")])[0::2] == (-2, "")
    # 两条都带约定日但日期不同、或一正一负：取 0 并写冲突
    value, best, why = eng.resolve([judged(2, d1, dim="M", agreed=date(2026, 11, 20)),
                                    judged(2, d1, dim="M", agreed=date(2026, 11, 25))])
    assert (value, best) == (0, None) and "同一天" in why
    value, _, why = eng.resolve([judged(1, d1), judged(-1, d1)])
    assert value == 0 and "同一天" in why
    # 同一天明确更正：采用更正
    assert eng.resolve([judged(2, d1), judged(1, d1, corrects=True)])[0] == 1
    # 同一段话两次抽取不一致：仍取绝对值小的，异号取 0
    assert eng.combine("N", [2, 1])[0] == 1 and eng.combine("N", [1, -1])[0] == 0
    # 走完整链路：同日 N1、N2 取 N2，不写冲突
    for text, value in (("门店负责人反馈流程需求", 1), ("门店负责人反馈试听体验流程需求", 2)):
        persist(qualified, "C10", "E02", text,
                Claim("N", value, text, "门店负责人", "门店负责人", elements={"scene": "试听体验"}))
    st = qual.assess(qualified).states["C10"]
    assert st.dim("N") == 2 and not st.conflicts


def test_later_statement_with_equal_or_higher_scope_prevails(qualified):
    eng = qual.engine(qualified)
    d0, d1 = date(2026, 11, 10), date(2026, 11, 18)
    # 同等权限、后来说的为准，不要求写“更正”；方向相同或相反都适用
    m2 = judged(2, d0, dim="M", agreed=date(2026, 11, 25))
    value, best, why, replaced = eng.resolve_full([m2, judged(1, d1, dim="M")])
    assert (value, why) == (1, "") and replaced == [(m2, best)]
    assert eng.resolve([judged(1, d0), judged(-1, d1)])[0] == -1
    # 更高权限的人后来的说法生效
    assert eng.resolve([judged(-1, d0), judged(2, d1, authority=2)])[0] == 2
    # 更低权限的人后来说相反的话：取 0；后来同为正数：取较高值
    value, _, why = eng.resolve([judged(2, d0, authority=2), judged(-1, d1, authority=1)])
    assert value == 0 and why
    assert eng.resolve([judged(1, d0, authority=2), judged(2, d1, authority=1)])[0] == 2
    # 二手转述不能取代一手说法
    assert eng.resolve([judged(2, d0), judged(1, d1, grade="二手")])[0] == 2


def test_same_person_refusal_without_correction_turns_to_workshop(qualified):
    c = TestClient(create_app())
    text = "品类采购经理表示拒绝评估"
    persist(qualified, "C01", "E01", text,
            Claim("M", -1, text, "品类采购经理", "品类采购经理", action="评估", polarity="negate"))
    a = qual.assess(qualified)
    st, d = a.states["C01"], a.decisions["C01"]
    # 11-04 品类采购经理“愿意约第二轮评估”被 11-18 同一人的明确拒绝取代
    assert st.dim("M", "R2") == -1 and d.refused == ["R2"]
    assert d.kind == "转向" and d.target == "R1" and "工作坊" in d.label
    assert any(t["action"] == "R1" and "能否约工作坊" in t["question"] for t in d.tasks)
    assert not any(t["action"] == "R2" or "评估" in t["question"] for t in d.tasks)
    row = next(r for r in c.get("/api/qualification").json()["customers"] if r["customer_id"] == "C01")
    assert any("11 月 4 日" in n and "11 月 18 日" in n for n in row["superseded_notes"])
    ledger = c.get("/api/qualification/evidence?customer_id=C01").json()
    old = next(r for r in ledger if r["dimension"] == "M" and r["value"] == 1)
    assert old["status"] == "SUPERSEDED" and "11 月 18 日" in old["status_note"]
    # 撤回新的拒绝后，旧证据恢复有效（台账记录本身没有被改）
    new = next(r for r in ledger if r["dimension"] == "M" and r["value"] == -1)
    c.post(f"/api/qualification/evidence/{new['id']}/withdraw", json={"reason": "录错"})
    assert qual.assess(qualified).states["C01"].dim("M", "R2") == 1


def test_turn_target_blocked_means_maintain(qualified):
    text = "品类采购经理表示拒绝评估"
    persist(qualified, "C01", "E01", text,
            Claim("M", -1, text, "品类采购经理", "品类采购经理", action="评估", polarity="negate"))
    a = qual.assess(qualified)
    st, ctx, decider = a.states["C01"], a.ctx, a.decider
    assert decider.decide(st, ctx).kind == "转向"
    # 资源账没有余量
    ctx.remaining = {**ctx.remaining, "R1": 0}
    d = decider.decide(st, ctx)
    assert d.kind == "维持" and "只做低成本接触" in d.label
    assert not any(t["action"] in ("R1", "R2") for t in d.tasks)
    ctx.remaining.pop("R1")
    # C 对工作坊记 -3：工作坊不可转；按第 5 节判定顺序，受限动作先判“暂停”（到解除日自动重开），不转向
    st.c_block["R1"] = date(2026, 12, 31)
    d = decider.decide(st, ctx)
    assert d.kind == "暂停" and d.until == date(2026, 12, 31)
    assert "R1" not in [a for a, _ in decider.turn_options(st, ctx, d.refused)]
    assert not any(t["action"] == "R2" for t in d.tasks)
    st.c_block.pop("R1")
    # 工作坊依赖的维度为 -1（有权方不同意）
    deny = "副总经理表示不同意开展工作坊"
    persist(qualified, "C01", "E01", deny, Claim("A", -1, deny, "副总经理", "副总经理", polarity="negate"))
    assert qual.assess(qualified).decisions["C01"].kind == "维持"


def test_turn_target_also_refused_means_maintain(qualified):
    text = "品类采购经理表示拒绝评估，也拒绝工作坊"
    persist(qualified, "C01", "E01", text,
            Claim("M", -1, "品类采购经理表示拒绝评估", "品类采购经理", "品类采购经理", action="评估", polarity="negate"),
            Claim("M", -1, text, "品类采购经理", "品类采购经理", action="工作坊", polarity="negate"))
    d = qual.assess(qualified).decisions["C01"]
    assert sorted(d.refused) == ["R1", "R2"] and d.kind == "维持"


def test_budget_is_judged_per_project_period(qualified):
    eng = qual.engine(qualified)
    day = qual.clock(qualified)
    no_budget = "品类采购经理确认本产品2026没有预算"
    reported = "品类采购经理确认本产品2027已上报"
    rows = (persist(qualified, "C02", "E01", no_budget,
                    Claim("B", -1, no_budget, "品类采购经理", "品类采购经理", polarity="negate",
                          elements={"project": "本产品", "period": "2026"}))
            + persist(qualified, "C02", "E01", reported,
                      Claim("B", 2, reported, "品类采购经理", "品类采购经理", elements={"project": "本产品", "period": "2027"})))
    items = [qual.as_judged(eng, r) for r in rows]
    customers = {"C02": {"segment_id": "E01"}}
    # 单一展示值负数优先，与证据顺序无关
    for order in (items, items[::-1]):
        st = eng.build_states(customers, order, day)["C02"]
        assert st.b == {"本产品|2026": -1, "本产品|2027": 2}
        assert st.dim("B") == -1 and st.b_blocked == ["本产品|2026"]
    a = qual.assess(qualified)
    d = a.decisions["C02"]
    assert d.kind == "核实" and d.budget_blocked == ["本产品|2026"]  # 不再整户暂停
    assert any("本产品 / 2026" in n and "推进商机、促成成交不排" in n for n in d.notes)
    from app.services.planning import build_input

    later = [lk for lk in build_input(qualified).locks if lk.customer_id == "C02" and lk.period == "LATER"]
    assert later and all(lk.mode == "FORBID" for lk in later)
    assert not any(lk.customer_id == "C02" and lk.period == "FIRST" for lk in build_input(qualified).locks)
    row = next(x for x in TestClient(create_app()).get("/api/qualification").json()["customers"] if x["customer_id"] == "C02")
    assert {i["scope_label"]: i["label"] for i in row["b_items"]} == {"本产品 / 2026": "否（本周期无预算）", "本产品 / 2027": "已上报"}


def fake_model(requests):
    """按纪要原文逐字给出引文，模拟两次独立抽取。"""

    def model(task, system, user, schema):
        requests.append(user)
        text = user.split("请抽取以下纪要：\n", 1)[1]
        cid = re.search(r"客户编号 (C\d+)", user)[1]
        if "授权" in text or cid == "C15":
            claim = {"dim": "A", "value": 2, "quote": text, "subject": cid, "speaker": "总部对接人", "role": "总部对接人",
                     "elements": {"specific_action": "培训"}, "covers": re.findall(r"C\d{2}", text)}
        else:
            agreed = re.search(r"\d{4}-\d{2}-\d{2}", text)[0]
            claim = {"dim": "M", "value": 2, "quote": text, "subject": cid, "action": "评估", "tense": "planned",
                     "speaker": "品类采购经理", "role": "品类采购经理", "corrects": "更正" in text,
                     "elements": {"accept": "同意", "contact": "品类采购经理", "date": agreed}}
        return schema.model_validate({"claims": [claim]}), {}

    return model


def test_model_gets_raw_note_and_correction_supersedes(qualified, monkeypatch):
    from app.rules.qualification import parse_dates

    assert parse_dates("约定11/25演示", 2026) == {date(2026, 11, 25)}

    requests = []
    monkeypatch.setattr(extract, "chat_json", fake_model(requests))
    c = TestClient(create_app())
    first = add_visit(c, "C01", "品类采购经理同意评估，定于2026-11-25，对接人品类采购经理")
    parent = next(r for r in first["evidence"] if r["dimension"] == "M")
    assert parent["value"] == 2 and parent["scope_key"] == "R2"
    # 更正改在客户明细做：改这一行的已知信号，旧证据作废留档，按新内容重抽
    correction = "品类采购经理更正：同意评估定于2026-12-02，对接人品类采购经理"
    fixed = c.put(f"/api/data/visits/{first['visit_id']}", json={**first, "known_signal": correction})
    assert fixed.status_code == 200, fixed.text
    assert requests[-1].endswith("请抽取以下纪要：\n" + correction)
    qualified.expire_all()
    old = qualified.get(QualEvidence, parent["id"])
    assert old.status == "WITHDRAWN" and old.status_note == "客户明细已修改"
    row = visit_row(c, first["visit_id"])
    new = next(r for r in row["evidence"] if r["dimension"] == "M" and r["status"] == "ACTIVE")
    assert new["parent_id"] == parent["id"] and new["version"] == 2 and new["corrects"]
    assert qual.assess(qualified).states["C01"].m_agreed["R2"] == date(2026, 12, 2)

    # 门店名原样交给模型，不替换成编号；总部授权按原文写明的客户编号继承
    hq_text = "总部对接人同意甲市门店（C16）培训"
    add_visit(c, "C15", hq_text)
    assert requests[-1].endswith("请抽取以下纪要：\n" + hq_text)
    stored = c.get("/api/qualification/evidence?customer_id=C15").json()
    assert any(r["quote"] == hq_text for r in stored)
    a = qual.assess(qualified)
    assert [a.states[cid].dim("A") for cid in ("C16", "C17")] == [2, 0]


@pytest.mark.parametrize("covers", [["甲市门店"], ["C16"]])
def test_store_name_only_still_inherits_authorization(qualified, monkeypatch, covers):
    """总部纪要只写门店名、不写编号：按 customer_names 识别出 C16，与改动前一样继承授权；模型拿到的仍是原文。"""
    hq_text = "总部对接人同意甲市门店培训"
    requests = []

    def model(task, system, user, schema):
        requests.append(user)
        claim = {"dim": "A", "value": 2, "quote": hq_text, "subject": "C15", "speaker": "总部对接人",
                 "role": "总部对接人", "elements": {"specific_action": "培训"}, "covers": covers}
        return schema.model_validate({"claims": [claim]}), {}

    monkeypatch.setattr(extract, "chat_json", model)
    c = TestClient(create_app())
    visit = add_visit(c, "C15", hq_text)
    assert len(requests) == 2 and all(u.endswith("请抽取以下纪要：\n" + hq_text) for u in requests)
    assert "'甲市门店': 'C16'" in requests[0]  # 对照表随提示词给模型，原文不替换
    row = next(e for e in visit["evidence"] if e["dimension"] == "A")
    assert row["quote"] == hq_text and row["covers"] == ["C16"]
    a = qual.assess(qualified)
    assert [a.states[cid].dim("A") for cid in ("C16", "C17")] == [2, 0]


def test_get_is_read_only_and_tick_advances_clock(qualified):
    c = TestClient(create_app())
    qual.recompute(qualified, "基线")
    qualified.commit()
    runs = len(qualified.exec(select(QualRun)).all())
    # 重算幂等：证据和时钟不变时不新增重算记录
    qual.recompute(qualified, "再算一次")
    qualified.commit()
    assert len(qualified.exec(select(QualRun)).all()) == runs
    from app.models import Setting, VerificationTask

    setting = qualified.get(Setting, qual.CLOCK)
    setting.value = {**setting.value, "as_of": "2026-11-25"}
    qualified.add(setting)
    qualified.commit()
    tasks = [(t.id, t.status, t.due_date) for t in qualified.exec(select(VerificationTask)).all()]
    for _ in range(2):
        data = c.get("/api/qualification").json()
    qualified.expire_all()
    assert data["as_of"] == "2026-11-25"
    assert len(qualified.exec(select(QualRun)).all()) == runs
    assert [(t.id, t.status, t.due_date) for t in qualified.exec(select(VerificationTask)).all()] == tasks
    assert all(t.get("id") for row in data["customers"] for t in row["tasks"] if t["dispatch"])
    assert c.post("/api/qualification/tick").status_code == 200


def test_duplicate_note_submission_is_harmless(qualified):
    eng = qual.engine(qualified)
    before = qual.snapshot(qual.assess(qualified))
    text = "反馈试听体验流程需求；能约演示"
    for _ in range(2):
        note = Note("C09-1105", "C09", "访谈记录", date(2026, 11, 5), text, segment_id="E02")
        runs = [Claim("N", 2, "反馈试听体验流程需求", "受访者", elements={"scene": "试听体验"}),
                Claim("M", 1, "能约演示", "受访者", action="演示")]
        qual.write_note(qualified, eng, note, [runs, runs], origin="test")
    qual.recompute(qualified, "重复提交")
    qualified.commit()
    a = qual.assess(qualified)
    assert qual.snapshot(a)["C09"] == before["C09"]
    # 同一份证据不算“实质性新证据”，不能用来重新预留
    basis = qual.reservation_basis(a, "R3", "C09")
    assert not qual.has_new_basis(basis, basis)


def test_refused_action_turns_to_other_action_or_maintains(qualified):
    c = TestClient(create_app())
    refusal = "门店负责人表示拒绝演示"
    persist(qualified, "C11", "E02", refusal,
            Claim("M", -1, refusal, "门店负责人", "门店负责人", action="演示", polarity="negate"))
    d = qual.assess(qualified).decisions["C11"]
    assert d.kind == "维持" and d.refused == ["R3"] and "R3" not in d.reservable
    assert not any("能否约" in t["question"] or t["action"] == "R3" for t in d.tasks)
    # 拒绝之后出现新回应，不再视为拒绝
    move_clock(c, "2026-11-19")
    r = c.post("/api/qualification/contacts", json={"customer_id": "C11", "on_date": "2026-11-19",
                                                    "channel": "电话", "person": "门店负责人", "outcome": "answered"})
    assert r.status_code == 200
    assert qual.assess(qualified).decisions["C11"].refused == []

    # 数码卖场拒绝评估、愿意工作坊：主行动转向工作坊
    workshop = "品类采购经理愿意参加工作坊"
    no_eval = "副总经理表示拒绝评估"
    persist(qualified, "C01", "E01", workshop + "；" + no_eval,
            Claim("M", 1, workshop, "品类采购经理", "品类采购经理", action="工作坊"),
            Claim("M", -1, no_eval, "副总经理", "副总经理", action="评估", polarity="negate"))
    d = qual.assess(qualified).decisions["C01"]
    assert d.refused == ["R2"] and d.kind == "加码" and d.reserve_action == "R1" and "转向" in d.label
    assert not any(t["action"] == "R2" for t in d.tasks)


def test_m2_backfill_window_then_zero_without_restoring_m1(qualified):
    c = TestClient(create_app())
    willing = "副总经理愿意评估"
    persist(qualified, "C02", "E01", willing, Claim("M", 1, willing, "副总经理", "副总经理", action="评估"))
    move_clock(c, "2026-11-19")
    agreed = "副总经理同意评估，对接人品类采购经理，双方约定2026-11-20"
    persist(qualified, "C02", "E01", agreed,
            Claim("M", 2, agreed, "副总经理", "副总经理", action="评估", tense="planned",
                  elements={"accept": "同意", "contact": "品类采购经理", "date": "2026-11-20"}))
    for day, value in (("2026-11-20", 2), ("2026-11-23", 2), ("2026-11-24", 0)):
        move_clock(c, day)
        a = qual.assess(qualified)
        st = a.states["C02"]
        assert st.dim("M", "R2") == value, day
        assert not a.decider.gates.can_lock("R2", st, a.ctx)
    assert any(j.dim == "M" and j.value == 2 for j in st.expired)
    row = next(x for x in c.get("/api/qualification").json()["customers"] if x["customer_id"] == "C02")
    assert not any(i["key"] == "R2" for i in row["m_items"])


def test_m_items_show_action_scope(qualified):
    data = TestClient(create_app()).get("/api/qualification").json()
    rows = {r["customer_id"]: r for r in data["customers"]}
    assert [(i["scope_label"], i["label"]) for i in rows["C16"]["m_items"]] == [("交流程资料", "已完成")]
    assert [(i["scope_label"], i["label"]) for i in rows["C09"]["m_items"]] == [("R3 演示", "口头愿意")]
    assert [s["id"] + " " + s["name"] for s in data["stages"]][-2] == "S1 有反馈"


def test_grade_follows_source_not_speaker(qualified):
    """说话人为空时，一手、转述只按证据来源判；样例的一手、转述判定和以前一致。"""
    eng = qual.engine(qualified)
    day = qual.clock(qualified)
    claim = Claim("M", 1, "能约演示", action="演示")
    for source, grade in (("访谈记录", "一手口头"), ("电话", "一手口头"), ("邮件", "一手书面"),
                          ("门店回复", "一手书面"), ("销售周报", "二手")):
        channel, reported = eng.source_channel(source)
        note = Note("g", "C09", source, day, "能约演示", channel=channel, reported=reported, segment_id="E02")
        [row] = eng.judge_note(note, [[claim], [claim]])
        assert (row.grade, row.speaker, row.role) == (grade, "", ""), source
    rows = qualified.exec(select(QualEvidence)).all()
    grades = {(r.customer_id, r.quote): r.source_grade for r in rows if r.kind == "dim"}
    assert grades[("C04", "提供了联系人")] == "一手口头" and grades[("C06", "只要资料")] == "一手书面"
    assert grades[("C03", "愿意看演示")] == "二手" and grades[("C08", "竞品已在试用")] == "二手"
    assert grades[("C15", "总部同意沟通")] == "一手口头"


def test_unwritten_speaker_and_budget_scope_are_not_stored(qualified):
    """抽取结果里原文没有的说话人、职务、预算项目和周期不入库。"""
    eng = qual.engine(qualified)
    day = qual.clock(qualified)
    text = "愿意看演示，未谈采购"
    note = Note("c", "C03", "访谈记录", day, text, segment_id="E01")
    runs = [Claim("B", -1, "未谈采购", "对接销售", "对接销售", polarity="negate",
                  project="本产品", elements={"project": "本产品", "period": "2026"}),
            Claim("M", 1, "愿意看演示", "受访者", action="看演示")]
    rows = qual.write_note(qualified, eng, note, [runs, runs], origin="test")
    assert all(r.speaker == "" and r.speaker_role == "" for r in rows)
    b = next(r for r in rows if r.dimension == "B")
    assert b.scope_key == "|" and qual.evidence_view(b, eng.cfg)["scope_label"] == ""
    # 原文写了的职务照记；前一句的职务不套到后一句
    note = Note("s", "C18", "电话纪要", day, "店长愿意听介绍；流程未给", segment_id="E03")
    k = Claim("K", 1, "店长愿意听介绍", "店长", "店长")
    assert eng.judge_note(note, [[k], [k]])[0].role == "店长"
    # 样例库：不再有补出来的说话人，C03 没有“本产品 / 2026”
    stored = qualified.exec(select(QualEvidence).where(QualEvidence.origin == "fixture")).all()
    made_up = {"受访者", "对接销售", "客户邮件", "参会门店", "门店", "总部对接人"}
    assert not {r.speaker for r in stored} & made_up and not {r.speaker_role for r in stored} & made_up
    assert {(r.customer_id, r.quote, r.speaker) for r in stored if r.speaker} == {
        ("C01", "品类采购经理愿意约第二轮评估", "品类采购经理"), ("C02", "门店负责人提供了联系人", "门店负责人"),
        ("C18", "店长愿意听介绍", "店长")}
    assert all("本产品" not in r.scope_key for r in stored)


def test_defer_next_month_rule_reads_rules_yaml(qualified, monkeypatch):
    """“本月排不出”→ 下月初再问：规则写在 rules.yaml（我们补的假设），页面写明是按规则推出的日期。"""
    d = qual.assess(qualified).decisions["C12"]
    assert d.kind == "暂停" and d.until == date(2026, 12, 1)
    assert d.reason == "原文：本月排不出时间；按规则下月初（2026-12-01）再问"
    assert qual.rules().validation["defer_rules"][0]["terms"] == ["本月", "排不出"]
    patched = qual.rules().model_copy(update={"validation": {**qual.rules().validation, "defer_rules": []}})
    monkeypatch.setattr(qual, "rules", lambda: patched)
    a = qual.assess(qualified)  # 规则摘要变了，按原始抽取重判
    assert a.decisions["C12"].kind != "暂停"


def test_stage_steps_plain_text(qualified):
    """节点图：阶段从低到高，箭头上的条件由 stages 生成，不出现阶段代号和维度代号。"""
    data = TestClient(create_app()).get("/api/qualification").json()
    assert data["stage_steps"] == [
        {"name": "未见反馈", "need": ""},
        {"name": "有反馈", "need": "八个方面里任一项有正面证据（竞争与限制除外）"},
        {"name": "有具体场景", "need": "需求匹配到 2 级"},
        {"name": "场景对上且已约评估或演示", "need": "再加评估或演示的下一步承诺到 2 级（已约定对接人和日期）"},
        {"name": "路径和授权已放行", "need": "再加决策路径、组织授权都到 2 级"},
        {"name": "有预算或采购依据", "need": "再加预算采购到 2 级"},
    ]
    counts = [sum(c["stage_name"] == s["name"] for c in data["customers"]) for s in data["stage_steps"]]
    assert counts == [3, 15, 1, 0, 0, 0]


@pytest.mark.parametrize("cid,action,term", [
    ("C09", "培训", "已举办"), ("C10", "培训", "已举办"), ("C09", "演示", "已完成")
])
def test_explicit_completion_when_one_run_omits_tense(qualified, cid, action, term):
    eng = qual.engine(qualified)
    text = f"门店负责人说，{action}{term}，试听体验环节效果好。"
    note = Note("done", cid, "访谈记录", qual.clock(qualified), text, segment_id="E02")
    runs = [[Claim("M", 3, text, "门店负责人", "门店负责人", action=action, tense=t)] for t in ("past", "")]
    assert eng.judge_note(note, runs)[0].value == 3
    conflict = Claim("M", 3, text, "门店负责人", "门店负责人", action=action, tense="planned")
    assert eng.judge_note(note, [runs[0], [conflict]])[0].value < 3


@pytest.mark.parametrize("text,tense", [
    ("培训尚未完成", ""), ("培训已举办", "planned"), ("如果培训已举办，再评估", ""),
    ("演示已完成，同意下一步做培训", ""), ("培训是否已完成", ""), ("培训已举办？", ""),
    ("未确认培训已举办", ""), ("培训暂未举行", ""),
])
def test_completion_needs_explicit_action_and_no_conflict(qualified, text, tense):
    note = Note("undone", "C09", "访谈记录", qual.clock(qualified), text, segment_id="E02")
    claim = Claim("M", 3, text, action="培训", tense=tense)
    assert qual.engine(qualified).validate(note, claim)[0] < 3
