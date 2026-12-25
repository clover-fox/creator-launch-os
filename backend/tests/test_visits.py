"""客户明细：一行一次拜访，保存即抽取；按行作废重抽，删客户作废留档，客户信号改动触发重抽。"""

import io
import re

from fastapi.testclient import TestClient
from sqlmodel import delete, select, update

from app.ai import extract
from app.main import create_app
from app.models import CustomerVisit, QualEvidence, TaskStatus, VerificationTask
from app.services import qualification as qual
from app.services.visits import migrate_visits


def model_quoting_note(requests, **extra):
    """两次独立抽取：引文取纪要原文（提示里「请抽取以下纪要」之后的部分）。"""

    def model(task, system, user, schema):
        requests.append(user)
        text = user.split("请抽取以下纪要：\n", 1)[1]
        cid = re.search(r"客户编号 (C\d+)", user)[1]
        claim = {"dim": "M", "value": 1, "quote": text, "subject": cid, "action": "评估",
                 "speaker": "品类采购经理", "role": "品类采购经理", **extra}
        return schema.model_validate({"claims": [claim]}), {}

    return model


def rows(c, cid=None):
    return [v for v in c.get("/api/data/visits").json() if cid is None or v["id"] == cid]


def add(c, cid, text, source="访谈记录", day="2026-11-18", **more):
    r = c.post("/api/data/visits", json={"id": cid, "last_contact": day, "known_signal": text, "source": source, **more})
    assert r.status_code == 200, r.text
    return next(v for v in rows(c) if v["visit_id"] == r.json()["visit_id"])


def first_round(c):
    sc = c.get("/api/scenarios").json()[0]
    if sc["result"] is None:
        sc = c.post(f"/api/scenarios/{sc['id']}/solve").json()
    caps = sc["result"]["usage"]["FIRST"]["caps"]
    return (sc["result"]["totals"]["first_cost_wan"], caps["person_days_cap"]["used"],
            caps["event_cap"]["used"], caps["deep_cap"]["used"])


def decisions(c):
    return {x["customer_id"]: (x["stage"], x["kind"], x["label"], x["reserve_action"],
                               sorted(t["key"] for t in x["tasks"] if t["dispatch"]))
            for x in c.get("/api/qualification").json()["customers"]}


def test_sample_replay_attaches_evidence_to_each_row(session):
    c = TestClient(create_app())
    visits = rows(c)
    assert len(visits) == 19 and len({v["id"] for v in visits}) == 19
    assert all(v["extract_state"] == "done" for v in visits)
    c01 = rows(c, "C01")[0]
    assert "下一步承诺" in c01["extracted"] and "关键人角色" in c01["extracted"]
    assert all(e["visit_id"] == c01["visit_id"] for e in c01["evidence"])
    assert rows(c, "C07")[0]["extracted"] == "没抽出维度"
    # 证据台账里每条回放证据都挂在对应客户的那一行上
    linked = {v.id: v.customer_id for v in session.exec(select(CustomerVisit)).all()}
    for row in session.exec(select(QualEvidence)).all():
        assert linked[row.visit_id] == row.customer_id
    assert first_round(c) == (11.4, 16, 3, 1)


def test_existing_sample_migration_keeps_empty_replay_results(session):
    session.exec(update(QualEvidence).values(visit_id=None))
    session.exec(delete(CustomerVisit))
    session.commit()

    migrate_visits(session)

    c = TestClient(create_app())
    visits = rows(c)
    assert len(visits) == 19 and all(v["extract_state"] == "done" for v in visits)
    assert rows(c, "C07")[0]["extracted"] == "没抽出维度"
    assert rows(c, "C19")[0]["extracted"] == "没抽出维度"
    assert all(row.visit_id is not None for row in session.exec(select(QualEvidence)))


def test_new_row_extracts_and_restore_sample_returns_to_baseline(session, monkeypatch):
    requests = []
    monkeypatch.setattr(extract, "chat_json", model_quoting_note(requests))
    c = TestClient(create_app())
    baseline = decisions(c)
    row = add(c, "C01", "品类采购经理同意评估", source="邮件", status="同意评估", pending_item="评估日期")
    assert len(requests) == 2
    assert row["extract_state"] == "done" and row["extracted"].startswith("下一步承诺")
    assert row["evidence"][0]["source_grade"] == "一手书面" and row["evidence"][0]["quote"] == "品类采购经理同意评估"
    # 同一客户ID两行；客户列表仍是 19 家，当前状态和待核事项取最近一次拜访
    assert len(rows(c, "C01")) == 2 and len(c.get("/api/data/customers").json()) == 19
    c01 = next(x for x in c.get("/api/data/customers").json() if x["id"] == "C01")
    assert (c01["status"], c01["pending_item"]) == ("同意评估", "评估日期")
    # 新客户ID：新增客户和它的第一次拜访
    new = add(c, "C20", "门店负责人同意评估", segment_id="E01", city="戊市", name="戊市医院")
    assert new["rows_of_customer"] == 1 and new["extract_state"] == "done"
    assert "C20" in decisions(c)
    # 恢复样例数据：回到原来的分级和首轮用量
    assert c.post("/api/sample-data/load").status_code == 200
    assert decisions(c) == baseline and first_round(c) == (11.4, 16, 3, 1)  # 补充拜访晚于 11-18，不改回放日的分级
    assert len(rows(c)) == 19 + 4  # 19 条原表拜访 + 三轮演示的 4 条补充拜访


def test_editing_a_row_only_withdraws_that_row(session, monkeypatch):
    requests = []
    monkeypatch.setattr(extract, "chat_json", model_quoting_note(requests))
    c = TestClient(create_app())
    sample = rows(c, "C01")[0]
    row = add(c, "C01", "品类采购经理同意评估")
    old_ids = [e["id"] for e in row["evidence"]]
    calls = len(requests)
    # 改备注、当前状态：不重抽
    assert c.put(f"/api/data/visits/{row['visit_id']}", json={**row, "note": "补充备注", "status": "已约"}).status_code == 200
    assert len(requests) == calls
    # 改已知信号：这一行的证据作废留档并重抽；样本那一行不动
    r = c.put(f"/api/data/visits/{row['visit_id']}", json={**row, "known_signal": "品类采购经理同意评估和演示"})
    assert r.status_code == 200 and len(requests) == calls + 2
    session.expire_all()
    for eid in old_ids:
        old = session.get(QualEvidence, eid)
        assert old.status == "WITHDRAWN" and old.status_note == "客户明细已修改"
    after = next(v for v in rows(c, "C01") if v["visit_id"] == row["visit_id"])
    assert any(e["status"] == "ACTIVE" and e["quote"] == "品类采购经理同意评估和演示" for e in after["evidence"])
    untouched = next(v for v in rows(c, "C01") if v["visit_id"] == sample["visit_id"])
    assert [e["id"] for e in untouched["evidence"]] == [e["id"] for e in sample["evidence"]]
    assert all(e["status"] != "WITHDRAWN" for e in untouched["evidence"])
    # 按客户统一的列：改其中一行，这家客户的所有行一起改
    assert c.put(f"/api/data/visits/{row['visit_id']}", json={**after, "name": "甲市一院"}).status_code == 200
    assert {v["name"] for v in rows(c, "C01")} == {"甲市一院"}
    # 删一行：只作废这一行，客户还在
    out = c.delete(f"/api/data/visits/{row['visit_id']}").json()
    assert out == {"ok": True, "customer_deleted": False}
    session.expire_all()
    assert all(r.status == "WITHDRAWN" for r in session.exec(select(QualEvidence).where(QualEvidence.visit_id == row["visit_id"])))
    assert len(rows(c, "C01")) == 1
    replacement = add(c, "C01", "品类采购经理同意了解")
    assert replacement["visit_id"] != row["visit_id"]
    assert not set(old_ids) & {r["id"] for r in replacement["evidence"]}


def test_delete_customer_withdraws_and_archives(session):
    c = TestClient(create_app())
    c.get("/api/tasks")
    open_tasks = [t for t in session.exec(select(VerificationTask).where(VerificationTask.customer_id == "C09")).all()
                  if t.status in (TaskStatus.TODO, TaskStatus.DOING)]
    assert open_tasks
    ids = [r.id for r in session.exec(select(QualEvidence).where(QualEvidence.customer_id == "C09")).all()]
    # 删掉它的最后一行 = 删除客户
    only = rows(c, "C09")[0]
    out = c.delete(f"/api/data/visits/{only['visit_id']}").json()
    assert out["customer_deleted"] and out["tasks_closed"] == len(open_tasks)
    session.expire_all()
    for eid in ids:  # 证据留档，不删
        row = session.get(QualEvidence, eid)
        assert row.status == "WITHDRAWN" and row.status_note == "客户已删除"
    for t in open_tasks:
        session.refresh(t)
        assert t.status == TaskStatus.CANCELLED and "客户已删除" in t.result
    assert "C09" not in decisions(c) and not rows(c, "C09")
    # 删除客户入口
    assert c.delete("/api/data/customers/C10").json()["customer_deleted"]
    assert "C10" not in decisions(c)


def test_segment_signal_change_reextracts_whole_segment(session, monkeypatch):
    requests = []
    monkeypatch.setattr(extract, "chat_json", model_quoting_note(requests))
    c = TestClient(create_app())
    impact = c.get("/api/data/segments/E01/impact").json()
    assert impact == {"segment_id": "E01", "customers": 8, "visits": 8}
    e01 = {v["visit_id"]: [e["id"] for e in v["evidence"]] for v in rows(c) if v["segment_id"] == "E01"}
    e02 = {v["visit_id"]: [(e["id"], e["status"]) for e in v["evidence"]] for v in rows(c) if v["segment_id"] == "E02"}
    seg = next(s for s in c.get("/api/data/segments").json() if s["id"] == "E01")
    r = c.put("/api/data/segments/E01", json={**seg, "known_signal": seg["known_signal"] + "；门店关心试听体验效率"})
    assert r.status_code == 200
    assert len(requests) == 2 * 8
    assert all("门店关心试听体验效率" in u and "背景只帮助理解" in u for u in requests)
    assert all(u.split("请抽取以下纪要：\n", 1)[1] != "门店关心试听体验效率" for u in requests)
    session.expire_all()
    for vid, ids in e01.items():
        for eid in ids:
            old = session.get(QualEvidence, eid)
            assert old.status == "WITHDRAWN" and old.status_note == "客户信号已修改"
    for v in rows(c):
        if v["visit_id"] in e01:
            assert v["extract_state"] == "done"
        if v["visit_id"] in e02:
            assert [(e["id"], e["status"]) for e in v["evidence"]] == e02[v["visit_id"]]


def test_delete_and_restore_segment_signal_reextracts_without_changing_membership(session, monkeypatch):
    requests = []
    monkeypatch.setattr(extract, "chat_json", model_quoting_note(requests))
    c = TestClient(create_app())
    segments = "/api/data/segments"
    signal = next(row for row in c.get(segments).json() if row["id"] == "E01")
    assert c.delete(f"{segments}/E01").status_code == 200
    assert len(requests) == 16 and all("背景（客群 E01" not in prompt for prompt in requests)
    assert "E01" not in {row["id"] for row in c.get(f"{segments}?signals_only=true").json()}
    assert "E01" in {row["id"] for row in c.get(segments).json()}
    assert c.get(f"{segments}/E01/impact").json()["customers"] == 8
    assert "C01" in decisions(c)
    assert any(e["status"] == "WITHDRAWN" for e in rows(c, "C01")[0]["evidence"])

    requests.clear()
    assert c.post(segments, json=signal).status_code == 200
    assert len(requests) == 16 and all("背景（客群 E01" in prompt for prompt in requests)
    assert "E01" in {row["id"] for row in c.get(f"{segments}?signals_only=true").json()}


def test_import_segment_signal_preview_is_read_only(session, monkeypatch):
    requests = []
    monkeypatch.setattr(extract, "chat_json", model_quoting_note(requests))
    c = TestClient(create_app())
    url = "/api/data/import/segments"
    csv = "id,name,known_signal,to_verify\nE01,数码卖场,确认试听体验要求,了解处理时长"
    files = {"file": ("signals.csv", csv.encode(), "text/csv")}
    before = c.get("/api/data/segments").json()
    res = c.post(f"{url}?preview=true", files=files)
    assert res.json() == {"impacts": [{"segment_id": "E01", "customers": 8, "visits": 8}]}
    assert c.get("/api/data/segments").json() == before and not requests
    assert c.post(url, files=files).status_code == 200
    assert len(requests) == 16 and all("确认试听体验要求" in prompt for prompt in requests)


def test_background_quote_is_rejected(session, monkeypatch):
    def model(task, system, user, schema):
        claim = {"dim": "N", "value": 2, "quote": "门店关心试听体验效率", "subject": "C01", "speaker": "品类采购经理",
                 "role": "品类采购经理", "elements": {"scene": "试听体验"}}
        return schema.model_validate({"claims": [claim]}), {}

    monkeypatch.setattr(extract, "chat_json", model)
    c = TestClient(create_app())
    seg = next(s for s in c.get("/api/data/segments").json() if s["id"] == "E01")
    c.put("/api/data/segments/E01", json={**seg, "known_signal": "门店关心试听体验效率"})
    row = rows(c, "C01")[0]
    assert row["extracted"] == "没抽出维度"
    assert all(e["value"] == 0 for e in row["evidence"] if e["status"] == "ACTIVE"), row["evidence"]


def test_current_status_is_not_evidence_and_latest_visit_supplies_pending_item(session, monkeypatch):
    def model(task, system, user, schema):
        claim = {"dim": "M", "value": 1, "quote": "品类采购经理同意评估", "subject": "C01", "action": "评估",
                 "speaker": "品类采购经理", "role": "品类采购经理"}
        return schema.model_validate({"claims": [claim]}), {}

    monkeypatch.setattr(extract, "chat_json", model)
    c = TestClient(create_app())
    row = add(c, "C01", "品类采购经理介绍了本门店工作", status="品类采购经理同意评估", pending_item="法务书面答复")
    assert row["extracted"] == "没抽出维度"
    assert all(e["value"] == 0 for e in row["evidence"])
    add(c, "C01", "品类采购经理介绍了本门店工作", day="2026-11-17", status="等候沟通", pending_item="门店排班")
    customer = next(r for r in c.get("/api/data/customers").json() if r["id"] == "C01")
    assert (customer["status"], customer["pending_item"]) == ("品类采购经理同意评估", "法务书面答复")


def test_source_table_decides_grade(session, monkeypatch):
    eng = qual.engine(session)
    for source in ("访谈记录", "会议纪要", "电话纪要", "电话"):
        assert eng.source_channel(source) == ("oral", False)
    for source in ("邮件", "门店回复"):
        assert eng.source_channel(source) == ("written", False)
    assert eng.source_channel("销售周报") == ("written", True)
    assert eng.source_channel("微信群截图") == ("written", True)  # 不认识的来源按转述算
    monkeypatch.setattr(extract, "chat_json", model_quoting_note([]))
    c = TestClient(create_app())
    grades = {src: add(c, "C02", f"品类采购经理同意评估（{src}）", source=src)["evidence"][0]["source_grade"]
              for src in ("电话", "门店回复", "销售周报", "微信群截图")}
    assert grades == {"电话": "一手口头", "门店回复": "一手书面", "销售周报": "二手", "微信群截图": "二手"}


def test_ai_not_connected_saves_row_and_allows_retry(session, monkeypatch):
    c = TestClient(create_app())  # 测试配置没有模型 api_key
    row = add(c, "C01", "品类采购经理同意评估")
    assert row["extract_state"] == "failed" and row["extract_state_text"] == "抽取失败"
    assert "AI 没连上" in row["extract_error"] and row["evidence"] == []
    monkeypatch.setattr(extract, "chat_json", model_quoting_note([]))
    assert c.post(f"/api/data/visits/{row['visit_id']}/extract").status_code == 200
    row = next(v for v in rows(c) if v["visit_id"] == row["visit_id"])
    assert row["extract_state"] == "done" and row["evidence"]


def test_csv_export_import_allows_multiple_rows_and_checks_unified_columns(session, monkeypatch):
    monkeypatch.setattr(extract, "chat_json", model_quoting_note([]))
    c = TestClient(create_app())
    add(c, "C01", "品类采购经理同意评估")
    text = c.get("/api/data/export/customers.csv").text.lstrip("﻿")
    lines = text.splitlines()
    assert lines[0].split(",")[:3] == ["visit_id", "id", "name"] and len(lines) == 21
    # 原样导回：不新增、不重抽
    r = c.post("/api/data/import/customers", files={"file": ("c.csv", io.BytesIO(text.encode()), "text/csv")})
    assert r.status_code == 200 and len(rows(c)) == 20
    # 同一客户ID两行，城市不一致：整批不写
    bad = lines[0] + "\n,C02,,E01,甲市,2026-11-18,门店负责人同意评估,邮件,,,,false\n,C02,,E01,乙市,2026-11-18,同意,邮件,,,,false\n"
    r = c.post("/api/data/import/customers", files={"file": ("c.csv", io.BytesIO(bad.encode()), "text/csv")})
    assert r.status_code == 400 and "城市" in r.text
    assert len(rows(c)) == 20
    good = lines[0] + "\n,C02,,E01,甲市,2026-11-18,门店负责人同意评估,邮件,,,,false\n,C02,,E01,甲市,2026-11-17,门店负责人同意演示,电话,,,,false\n"
    r = c.post("/api/data/import/customers", files={"file": ("c.csv", io.BytesIO(good.encode()), "text/csv")})
    assert r.status_code == 200 and len(rows(c, "C02")) == 3
