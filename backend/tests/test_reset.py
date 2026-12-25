"""一键重置演示数据：先备份当前库，再回到样例初始状态（19 条拜访 + 4 条三轮演示补充拜访、回放证据、权重 1.0、
基础数据原值、51 条核实行动、0 条方案行动）。"""

import sqlite3
from datetime import date, datetime

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, SQLModel, select

from app.db import get_engine
from app.main import create_app
from app.models import (
    Action,
    CustomerVisit,
    LedgerEntry,
    PhaseLimit,
    PlanAnalysis,
    Segment,
    SegmentWeight,
    SegmentWeightLog,
    VerificationTask,
)
from app.services import reset as reset_svc

RULES = reset_svc.BACKEND_ROOT / "data" / "qualification" / "rules.yaml"


def snapshot() -> dict[str, list]:
    """每张表的全部行（去掉时间戳和自增编号），用来比较重置后是否和样例初始完全一样。
    拜访记录号是 AUTOINCREMENT，重置后接着往上编，旧后台任务不会写到新行上，所以不比编号。"""
    out = {}
    with Session(get_engine()) as s:
        for table in SQLModel.metadata.sorted_tables:
            rows = s.connection().execute(table.select()).mappings().all()
            out[table.name] = sorted(
                (repr({k: v for k, v in r.items() if not isinstance(v, datetime) and not k.endswith("_at")
                       and not (k == "id" or k.endswith("_id")) or isinstance(v, str)})
                 for r in rows))
    return out


@pytest.fixture()
def backups(tmp_path, monkeypatch):
    monkeypatch.setattr(reset_svc, "BACKUP_DIR", tmp_path / "backups")
    return tmp_path / "backups"


def make_mess(c: TestClient, session: Session) -> None:
    """造一批演示中会产生的数据：手工拜访、方案分析和资源账、权重修改、改基础数据、手工任务。"""
    session.add(CustomerVisit(customer_id="C01", last_contact=date(2026, 11, 20), known_signal="手工新增的拜访",
                              source="电话", extract_state="done"))
    session.add(VerificationTask(customer_id="C02", question="手工加的核实任务"))
    session.commit()
    assert c.post("/api/analyses", json={"confirm_replace": True, "as_of": "2026-11-18", "goal": "screen"}).status_code == 200
    assert c.put("/api/segment-weights", json={"weights": {"E01": 2}}).status_code == 200
    assert c.put("/api/data/segments/E01", json={"known_signal": "改过的信号"}).status_code == 200
    assert c.put("/api/data/actions/R1", json={"unit_cost_wan": 9.9}).status_code == 200
    assert c.put("/api/data/limits/FIRST", json={"budget_wan": 3}).status_code == 200


def test_reset_restores_sample_and_backs_up(demo_session, backups):
    session = demo_session
    c = TestClient(create_app())
    baseline = snapshot()
    rules_before = RULES.read_bytes()

    make_mess(c, session)
    dirty = snapshot()
    assert dirty != baseline
    with Session(get_engine()) as s:
        assert len(s.exec(select(PlanAnalysis)).all()) >= 1
        assert s.exec(select(SegmentWeightLog)).first() is not None
        dirty_visits = len(s.exec(select(CustomerVisit)).all())
    assert dirty_visits == 24

    r = c.post("/api/sample-data/reset")
    assert r.status_code == 200, r.text
    body = r.json()

    # 备份文件生成，里面是重置前的数据（20 条拜访、有方案分析）
    files = list(backups.glob("*.db"))
    assert [f.name for f in files] == [body["backup"]]
    assert body["backup"].startswith("memory-before-reset-")
    with sqlite3.connect(files[0]) as db:
        assert db.execute("SELECT count(*) FROM customervisit").fetchone()[0] == dirty_visits
        assert db.execute("SELECT count(*) FROM plananalysis").fetchone()[0] >= 1
        assert db.execute("SELECT count(*) FROM segmentweightlog").fetchone()[0] >= 1

    # 各表回到样例初始状态
    assert snapshot() == baseline
    assert body["visits"] == 23 and body["analyses"] == 0 and body["weight_logs"] == 0
    assert body["work_items"] == {"plan": 0, "verify": 51} and body["sim_batches"] == 0
    with Session(get_engine()) as s:
        assert s.exec(select(PlanAnalysis)).first() is None
        assert s.exec(select(LedgerEntry)).first() is None
        assert s.exec(select(SegmentWeightLog)).first() is None
        assert all(w.weight == 1.0 for w in s.exec(select(SegmentWeight)).all())
        assert "改过的信号" not in s.get(Segment, "E01").known_signal
        assert s.get(Action, "R1").unit_cost_wan != 9.9
        assert s.get(PhaseLimit, "FIRST").budget_wan != 3
        assert not s.exec(select(VerificationTask).where(VerificationTask.question == "手工加的核实任务")).first()

    # 页面接口：默认分析日仍是演示回放日，权重全 1.0，19 家客户
    assert c.get("/api/status").json()["decision_date"] == "2026-11-18"
    assert [x["weight"] for x in c.get("/api/segment-weights").json()["segments"]] == [1.0, 1.0, 1.0]
    assert len(c.get("/api/data/visits").json()) == 23
    assert c.get("/api/analyses").json() == []
    assert c.get("/api/analyses/defaults").json()["replay_date"] == "2026-11-18"
    assert RULES.read_bytes() == rules_before  # 规则文件不动


def test_reset_twice_keeps_both_backups(session, backups):
    c = TestClient(create_app())
    a = c.post("/api/sample-data/reset").json()["backup"]
    b = c.post("/api/sample-data/reset").json()["backup"]
    assert a != b and sorted(f.name for f in backups.glob("*.db")) == sorted([a, b])
