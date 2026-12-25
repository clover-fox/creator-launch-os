import io

from fastapi.testclient import TestClient

from app.main import create_app


def client(session):
    return TestClient(create_app())


def test_master_crud_and_resolve(session):
    c = client(session)
    assert len(c.get("/api/data/customers").json()) == 19
    sc = c.get("/api/scenarios").json()[0]
    r = c.post(f"/api/scenarios/{sc['id']}/solve").json()
    assert r["result"]["totals"]["first_cost_wan"] == 11.4
    # 修改首轮预算 → 场景结果作废 → 重算
    c.put("/api/data/limits/FIRST", json={"budget_wan": 10})
    r = c.get("/api/scenarios").json()[0]
    assert r["result"]["usage"]["FIRST"]["caps"]["budget_wan"]["cap"] == 10
    assert r["result"]["usage"]["FIRST"]["caps"]["budget_wan"]["used"] <= 10


def test_actions_table_has_no_retired_columns(session):
    c = client(session)
    row = c.get("/api/data/actions").json()[0]
    assert not {"eligible_customer_ids", "prerequisite_action_id", "prerequisite_scope"} & set(row)
    header = c.get("/api/data/export/actions.csv").text.lstrip("﻿").splitlines()[0].split(",")
    assert header == ["id", "segment_id", "name", "category", "unit_cost_wan", "unit_person_days", "count_cap", "enabled"]
    # 旧格式 CSV 里多出的三列被忽略，不报错
    old = ("id,segment_id,name,category,unit_cost_wan,unit_person_days,count_cap,eligible_customer_ids,"
           "prerequisite_action_id,prerequisite_scope,enabled\nR6,E03,连锁门店动销培训,DEEP,2.6,4,2,\"C16,C17\",R5,ANY,true\n")
    out = c.post("/api/data/import/actions", files={"file": ("actions.csv", io.BytesIO(old.encode()), "text/csv")})
    assert out.status_code == 200, out.text


def test_sample_reload_is_qualification_only(session):
    c = client(session)
    assert c.post("/api/sample-data/load").json()["customers"] == 19
    status = c.get("/api/status").json()
    assert status["decision_date"] == "2026-11-18" and "qualification_enabled" not in status
    assert c.get("/api/scenarios").json()[0]["name"] == "首轮分级方案"
    assert len(c.get("/api/qualification").json()["customers"]) == 19


def test_retired_legacy_endpoints_are_gone(session):
    c = client(session)
    for method, url in (("get", "/api/rules"), ("get", "/api/outcomes"), ("get", "/api/version-outcomes"),
                        ("get", "/api/scoring"), ("get", "/api/opportunities"), ("delete", "/api/allocation"),
                        ("post", "/api/evidence"), ("get", "/api/evidence"), ("get", "/api/qualification/legacy")):
        assert getattr(c, method)(url).status_code in (404, 405), url


def test_scenario_compare_and_validate(session):
    c = client(session)
    base = c.get("/api/scenarios").json()[0]
    assert c.post("/api/scenarios", json={"name": "砍预算", "overrides": {}}).status_code == 410  # 旧场景只读留档
    d = c.get(f"/api/compare?a={base['id']}&b={base['id']}").json()["diff"]
    assert not d["removed"]
    v = c.post("/api/plans/validate", json={"items": [{"period": "FIRST", "action_id": "R1"}] * 3}).json()
    assert v["violations"]


def test_review_is_part_of_analysis(session):
    c = client(session)
    assert c.post("/api/reviews", json={"base_scenario_id": 1}).status_code == 410
    assert c.get("/api/reviews").status_code == 200  # 旧复盘记录只读留档
    early = c.post("/api/analyses", json={"confirm_replace": True, "as_of": "2026-11-18", "goal": "screen"}).json()
    assert not early["snapshot"]["review"]["is_review"]
    rv = c.post("/api/analyses", json={"confirm_replace": True, "as_of": "2026-12-18", "goal": "screen"}).json()
    assert rv["snapshot"]["review"]["is_review"]
    assert {r["segment_id"] for r in rv["snapshot"]["review"]["cohorts"]} == {"E01", "E02", "E03"}
    assert rv["previous"]["a"]["id"] == early["id"]


def test_old_db_drops_legacy_rejudge_tables(session):
    """旧库里第一版原型的旧证据表和重判留档表：启动时删掉，不报错。"""
    from sqlalchemy import inspect, text

    from app.db import get_engine, init_db

    with get_engine().begin() as conn:
        conn.execute(text('CREATE TABLE IF NOT EXISTS "evidence" (id INTEGER PRIMARY KEY, customer_id TEXT)'))
        conn.execute(text('CREATE TABLE IF NOT EXISTS "legacyrejudge" (id INTEGER PRIMARY KEY, evidence_id INTEGER)'))
        conn.execute(text('INSERT INTO "legacyrejudge" (evidence_id) VALUES (1)'))
    init_db()
    tables = set(inspect(get_engine()).get_table_names())
    assert not {"evidence", "legacyrejudge"} & tables
    assert len(client(session).get("/api/qualification").json()["customers"]) == 19


def test_backend_can_start_while_frontend_assets_are_rebuilding(monkeypatch, tmp_path):
    from app import main

    monkeypatch.setattr(main, "FRONTEND_DIST", tmp_path)
    assert main.create_app()
