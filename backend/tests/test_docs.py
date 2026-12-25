"""系统说明文档（docs/系统说明.md）与代码保持一致：改了规则而没改文档，这里会失败。"""

import re
from pathlib import Path

import yaml
from fastapi.testclient import TestClient

from app.main import create_app
from app.rules.qualification import ORG_ROLES

ROOT = Path(__file__).resolve().parents[2]
DOC = (ROOT / "docs" / "系统说明.md").read_text(encoding="utf-8")
RULES_DOC = (ROOT / "docs" / "customer-qualification-rules.md").read_text(encoding="utf-8")


def _gate_text(conds: list) -> str:
    """把 rules.yaml 里的顶层字符串条件转成文档写法（附加条件 if/then 不在表里逐字核对）。"""
    out = []
    for c in conds:
        if not isinstance(c, str) or c.startswith("fact:") or c.startswith("C!="):
            continue
        if ":" in c:
            out.append(f"`{c}`")
        else:
            out.append(c.replace(">=", "≥"))
    return out


RULES = yaml.safe_load((ROOT / "backend" / "data" / "qualification" / "rules.yaml").read_text(encoding="utf-8"))


def test_org_and_prereq_gates_match_rules():
    """动作关卡表里的 org:/done:/chain_done: 与维度条件，与 rules.yaml 一致。"""
    for aid, a in RULES["actions"].items():
        row = next((ln for ln in DOC.splitlines() if ln.startswith(f"| {aid} ")), None)
        assert row, aid
        reserve_cell, lock_cell = row.split("|")[2], row.split("|")[3]
        for part in _gate_text(a["reserve"]):
            assert part in reserve_cell, (aid, "reserve", part)
        for part in _gate_text(a["lock"]):
            if part.startswith("N!="):
                continue
            assert part in lock_cell, (aid, "lock", part)


def test_org_roles_documented():
    for role in ORG_ROLES:
        assert f"`org:{role}`" in DOC
        assert f"`org:{role}`" in RULES_DOC
    assert "`members`" in DOC and "`members`" in RULES_DOC
    # 旧字段已下线，文档里只能作为"不再有"出现
    for old in ("可投客户", "前置范围"):
        for ln in DOC.splitlines():
            if old in ln:
                assert "不再" in ln, ln


def test_first_round_totals(session):
    """首轮结论与方案分析（2026-11-18、首轮资源、筛选意向）一致。"""
    c = TestClient(create_app())
    r = c.post("/api/analyses", json={"confirm_replace": True, "as_of": "2026-11-18", "goal": "screen", "resources": {}}).json()
    u, t = r["result"]["usage"], r["result"]["totals"]
    text = (f"{u['budget_wan']['used']:.1f} 万、{u['person_days']['used']:g} 人天、"
            f"{u['event_cap']['used']:g} 场活动、{u['deep_cap']['used']:g} 次深度项")
    assert text in DOC, text
    by_action: dict[str, list[str]] = {}
    for it in sorted(r["result"]["items"], key=lambda x: (x["action_id"], x["customer_id"])):
        by_action.setdefault(it["action_id"], []).append(it["customer_id"])
    for aid, cids in by_action.items():
        assert re.search(rf"\| {aid} [^|]+\| {'、'.join(cids)} \|", DOC), (aid, cids)
    assert f"客户得分合计 {t['score']:g}" in DOC
    rec = c.get("/api/analyses/recommend?as_of=2026-11-18").json()
    assert rec["recommended"] == "screen" and "推荐「筛选意向」" in DOC
    close = c.post("/api/analyses", json={"confirm_replace": True, "as_of": "2026-11-18", "goal": "close", "resources": {}}).json()
    assert close["status"] == "diagnostic" and "促成成交」没有客户满足条件" in DOC


def test_score_rule(session):
    assert "八个维度直接相加，不设权重" in DOC
    for old in ("推进分", "里程碑", "战略价值", "打 0.8 折", "×0.8"):
        assert old not in DOC, old


def test_legacy_rejudge_retired_from_docs():
    """旧记录按新规则重判已删掉：系统说明、分级规则定稿、README 里都不再出现。"""
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    for text in (DOC, RULES_DOC, readme):
        assert "重判" not in text and "旧台账" not in text


def test_c03_and_c01_actions(session):
    by = {x["customer_id"]: x for x in TestClient(create_app()).get("/api/qualification").json()["customers"]}
    assert f"主行动是\"{by['C03']['label']}\"" in DOC
    assert by["C01"]["label"] == "加码：可排 R2" and "C01 的 R2 只是「可排」" in DOC
    # 旧说法（先占名额、到期退回、锁定才花钱）不再出现
    for old in ("先占名额", "最长 7 天", "锁定才", "真正花钱"):
        assert old not in DOC, old


def test_allocation_config_and_r7_retired_from_docs():
    """分配配置页和 R7 已去掉；首轮核实预留和解约规则也已去掉，假设表里写明「不再」。"""
    assert "分配配置" not in DOC and "R7" not in DOC and "远程支持" not in DOC
    rows = {ln.split("|")[1].strip(): ln for ln in DOC.splitlines() if ln.startswith("| ")}
    assert "不再预留" in rows["首轮核实预留"] and "不再有" in rows["解约规则"]
    assert "verify_reserve" not in RULES and "commitments" not in RULES
    for old in ("审批", "方案与场景", "第30天复盘"):
        assert all("不再" in ln for ln in DOC.splitlines() if old in ln), old
    assert "R7" not in RULES["actions"] and "done:R7" not in RULES["actions"]["R5"]["reserve"]
