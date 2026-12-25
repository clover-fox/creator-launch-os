"""手动抽取：按拜访修订，验证留档、并发、规则和重算。"""

from datetime import date

import pytest
from fastapi.testclient import TestClient
from sqlmodel import select

from app.ai import extract
from app.main import create_app
from app.models import CustomerVisit, QualEvidence, RawNote
from app.rules.qualification import Claim
from app.services import qualification as qual
from app.services import visits


@pytest.fixture
def client(session):
    return TestClient(create_app())


def editor(client, vid):
    return client.get(f"/api/data/visits/{vid}/manual").json()


def save(client, doc, changes=(), remove=(), status=200):
    res = client.put(f"/api/data/visits/{doc['visit_id']}/manual",
                     json={"revision": doc["revision"], "changes": list(changes), "remove_ids": list(remove)})
    assert res.status_code == status, res.text
    return res.json()


def visit(client, cid, text, source="访谈记录", day="2026-11-18"):
    res = client.post("/api/data/visits", json={"id": cid, "known_signal": text, "source": source, "last_contact": day})
    return editor(client, res.json()["visit_id"])


def edit(dim, level, quote, **kwargs):
    return {"dimension": dim, "value": level, "quote": quote, **kwargs}


def decision(client, cid):
    return next(c for c in client.get("/api/qualification").json()["customers"] if c["customer_id"] == cid)


def test_edit_llm_keeps_other_visits_original_outputs_and_revalidates(client, session, monkeypatch):
    calls = []

    def model(task, system, user, schema):
        calls.append(task)
        return schema.model_validate({"claims": [
            {"dim": "N", "value": 1, "subject": "C09", "quote": "试听体验流程有需求"},
            {"dim": "M", "value": 1, "subject": "C09", "quote": "愿意培训", "action": "培训"},
        ]}), {}

    monkeypatch.setattr(extract, "chat_json", model)
    first = editor(client, 9)
    doc = visit(client, "C09", "试听体验流程有需求，愿意培训")
    assert len(doc["dimensions"]) == 8 and doc["entries"][0]["origin"] == "llm"
    n, m = [e["edit"] for e in doc["entries"]]
    assert (n["value"], m["action"]) == (1, "培训")
    before = session.get(QualEvidence, n["id"]).extraction
    changes = [{**n, "value": 2, "elements": {"scene": "试听体验"}}, m]
    assert save(client, doc, changes)["saved"] == 1
    save(client, doc, changes, status=409)
    assert len(calls) == 2
    earlier = editor(client, 9)
    assert earlier["revision"] == first["revision"]
    assert [e["edit"] for e in earlier["entries"]] == [e["edit"] for e in first["entries"]]
    assert earlier["entries"][0]["status"] == "SUPERSEDED"
    new = editor(client, doc["visit_id"])
    assert [e["edit"] for e in new["entries"]][0] == m
    revised = new["entries"][1]
    assert revised["edit"]["value"] == 2 and revised["edit"]["elements"] == {"scene": "试听体验"}
    assert revised["origin"] == "manual"
    old = session.get(QualEvidence, n["id"])
    row = session.get(QualEvidence, revised["edit"]["id"])
    assert old.extraction == before and old.status == "WITHDRAWN" and old.runs == [1, 1]
    assert row.runs == [] and row.parent_id == n["id"] and row.version == 2
    assert row.valid_until == date(2027, 1, 17)
    assert "runs" not in row.extraction and row.extraction["manual"]["value"] == 2
    monkeypatch.setattr(qual, "VALIDATOR_VERSION", 88)
    assert qual.assess(session).states["C09"].m == {"R3": 1, "R4": 1}
    qual.refresh_judgements(session)
    assert row.value == 2 and row.runs == []
    assert client.post(f"/api/qualification/evidence/{row.id}/withdraw", json={"reason": "录错"}).is_success
    save(client, new, remove=[m["id"]], status=409)
    assert [e["edit"] for e in editor(client, doc["visit_id"])["entries"]] == [m]


def test_offline_scopes_and_one_removal(client):
    doc = visit(client, "C01", "愿意评估，愿意工作坊。甲项目今年已上报，乙项目明年已批准。")
    assert doc["extract_state"] == "failed" and not doc["entries"]
    changes = [edit("M", 1, "愿意评估", action="评估"), edit("M", 1, "愿意工作坊", action="工作坊"),
               edit("B", 2, "甲项目今年已上报", elements={"project": "甲项目", "period": "今年"}),
               edit("B", 3, "乙项目明年已批准", elements={"project": "乙项目", "period": "明年"})]
    save(client, doc, changes)
    doc = editor(client, doc["visit_id"])
    assert doc["extract_state"] == "done"
    c = decision(client, "C01")
    assert c["m"] == {"R2": 1, "R1": 1} and c["b"] == {"甲项目|今年": 2, "乙项目|明年": 3}
    assert "相同范围" in save(client, doc, [changes[0]], status=400)["detail"]
    save(client, doc, remove=[doc["entries"][2]["edit"]["id"]])
    assert decision(client, "C01")["b"] == {"乙项目|明年": 3}
    assert editor(client, doc["visit_id"])["entries"] == doc["entries"][:2] + doc["entries"][3:]


def test_clear_recomputes_tasks_and_later_plans_only(client):
    plan = {"as_of": "2026-11-18", "goal": "screen", "resources": {}, "confirm_replace": True}
    old = client.post("/api/analyses", json=plan).json()
    assert "C09" in [i["customer_id"] for i in old["items"]]
    doc = editor(client, 9)
    n, m = [e["edit"] for e in doc["entries"]]
    assert n["elements"] == {"scene": "试听体验"}
    before = client.get("/api/tasks").json()
    save(client, doc, remove=[m["id"]])
    assert decision(client, "C09")["dimensions"]["M"]["value"] == 0
    assert client.get("/api/tasks").json() != before
    assert client.get(f"/api/analyses/{old['id']}").json()["snapshot"] == old["snapshot"]
    new = client.post("/api/analyses", json=plan).json()
    assert "C09" not in [i["customer_id"] for i in new["items"]]
    assert client.get(f"/api/analyses/{old['id']}").json()["snapshot"] == old["snapshot"]


def test_rejection_is_atomic_and_scoped(client, session):
    doc = editor(client, 9)
    n, m = [e["edit"] for e in doc["entries"]]
    other = editor(client, 10)["entries"][0]["edit"]["id"]
    save(client, doc, remove=[other], status=400)
    save(client, doc, [{**n, "id": other}], status=400)
    save(client, doc, [{**n, "dimension": "K"}], status=400)
    save(client, doc, [edit("Z", 1, n["quote"])], status=400)
    save(client, doc, [edit("P", 3, n["quote"])], status=400)
    save(client, doc, [edit("M", True, "愿意演示")], status=422)
    save(client, doc, [edit("D", 1, "不在原文中")], status=400)
    save(client, doc, [edit("M", 1, m["quote"], action="评估")], status=400)
    save(client, doc, [edit("B", 2, n["quote"])], status=400)
    assert "注册证" in save(client, doc, [{**n, "value": 3}], status=400)["detail"]
    # 第一条已写入事务，第二条校验不过，改级、清除和新增原文都不能落库。
    response = save(client, doc, [edit("N", 1, n["quote"], id=n["id"]),
                                  edit("K", 3, n["quote"])], remove=[m["id"]], status=400)
    assert "缺要素" in response["detail"]
    assert editor(client, 9) == doc
    assert session.exec(select(RawNote)).first() is None
    assert client.get("/api/data/visits/9999/manual").status_code == 404


def test_sources_dates_authority_covers_and_compliance(client):
    quote = "品类采购经理确认11月21日演示"
    doc = visit(client, "C10", quote, source="销售周报")
    m = edit("M", 2, quote, action="演示", elements={"date": "11月21日", "contact": "品类采购经理"})
    assert "二手" in save(client, doc, [m], status=400)["detail"]
    doc = visit(client, "C10", quote, source="邮件")
    save(client, doc, [{**m, "elements": {**m["elements"], "date": "11月22日"}}], status=400)
    save(client, doc, [m])
    assert decision(client, "C10")["m"]["R3"] == 2
    assert editor(client, doc["visit_id"])["entries"][0]["valid_until"] == "2026-11-21"
    doc = visit(client, "C15", "总部同意C16门店培训")
    auth = edit("A", 2, doc["known_signal"], elements={"specific_action": "培训"})
    save(client, doc, [{**auth, "covers": ["C17"]}], status=400)
    save(client, doc, [{**auth, "covers": ["C16"]}])
    assert decision(client, "C16")["dimensions"]["A"]["value"] == 2
    assert decision(client, "C17")["dimensions"]["A"]["value"] == 0
    doc = visit(client, "C10", "品类采购经理说不能申报。演示有档期限制至11月30日")
    negative = edit("P", -1, "品类采购经理说不能申报")
    assert "权限" in save(client, doc, [negative], status=400)["detail"]
    save(client, doc, [{**negative, "role": "品类采购经理"}, edit("C", -3, "演示有档期限制至11月30日",
         elements={"restricted_action": "R3", "end_date": "11月30日"})])
    assert decision(client, "C10")["dimensions"]["C"]["value"] == -3
    doc = visit(client, "C10", "客户提出试听体验需求", day="")
    assert "日期" in save(client, doc, [edit("N", 1, doc["known_signal"])], status=400)["detail"]


def test_running_late_job_and_retry_cannot_replace_manual(client, session):
    doc = visit(client, "C01", "品类采购经理愿意评估")
    vid = doc["visit_id"]
    _, seq = visits.queue(session, session.get(CustomerVisit, vid))
    session.commit()
    prep = visits.prepare(vid, seq)
    changes = [edit("K", 1, doc["known_signal"], role="品类采购经理")]
    save(client, doc, changes, status=409)
    save(client, editor(client, vid), changes)
    current = editor(client, vid)
    assert not client.post(f"/api/data/visits/{vid}/extract").json()["extracting"]
    visits.finish(prep, [[Claim("M", 1, doc["known_signal"], action="评估")]] * 2)
    visits.mark_failed(vid, seq, "迟到的失败")
    assert editor(client, vid) == current
    assert current["entries"][0]["origin"] == "manual" and current["extract_state"] == "done"
