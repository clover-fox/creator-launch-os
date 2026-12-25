"""抽取评测打分（客户分级口径）：维度取值折算回推进 / 采购 / 需求 / 风险四类后比对标注。"""

from app.evals.extract_eval import aggregate, fold, runnable_customer, score_case

CASE = {
    "id": "X",
    "trap": "t",
    "expect": [{"customer_ids": ["C04"], "claims": {"PURCHASE": ["INTENT", "PENDING"], "ENGAGEMENT": ["COMMITTED"]}}],
}


def run(final, raw=None):
    return {"C04": {"final": final, "raw": raw if raw is not None else final}}


def test_fold_maps_dimensions_to_signal_types():
    got = fold([{"dim": "M", "value": 2}, {"dim": "M", "value": 1}, {"dim": "P", "value": 1}, {"dim": "N", "value": 3},
                {"dim": "C", "value": -1}, {"dim": "K", "value": 2}])
    assert got == {"ENGAGEMENT": "COMMITTED", "PURCHASE": "INTENT", "NEED": "VERIFIED", "RISK": "INTENT"}
    assert fold([{"dim": "B", "value": 2}])["PURCHASE"] == "VERIFIED"
    assert fold([{"dim": "M", "value": -1}]) == {"RISK": "COMMITTED"}
    assert fold([{"dim": "M", "value": 0}]) == {"ENGAGEMENT": "PENDING"}


def test_fact_overclaim_detected_and_rules_catch_raw_overclaim():
    s = score_case(CASE, run([{"dim": "P", "value": 2}, {"dim": "M", "value": 1}]))
    p, e = s["expect"][0]["claims"]
    assert p["fact_over"] and not p["correct"] and not p["caught"]
    assert e["under"] and not e["fact_over"]
    # 模型原话判成 P2，规则校验降回 P1：算“被规则拦下”
    s = score_case(CASE, run([{"dim": "P", "value": 1}, {"dim": "M", "value": 2}], raw=[{"dim": "P", "value": 2}]))
    p, e = s["expect"][0]["claims"]
    assert p["correct"] and p["caught"] and p["raw_fact_over"] and not p["fact_over"] and e["correct"]


def test_absent_and_unrunnable_cases():
    s = score_case(CASE, {})
    assert not s["expect"][0]["matched"] and s["expect"][0]["claims"] == []
    assert runnable_customer([None]) is None and runnable_customer(["C05", "C06", None]) == "C05"


def test_aggregate_rates():
    good = score_case(CASE, run([{"dim": "P", "value": 0}, {"dim": "M", "value": 2}]))
    bad = score_case(CASE, run([{"dim": "P", "value": 2}, {"dim": "M", "value": 2}]))
    runs = [
        {"score": good, "meta": [{"repaired": False}], "latency_s": 1.0},
        {"score": bad, "meta": [{"repaired": True}, {"repaired": False}], "latency_s": 3.0},
        {"skipped": "不适用"},
    ]
    m = aggregate(runs)
    assert m["fact_overclaim_rate"] == 0.5
    assert m["claim_accuracy"] == 0.75
    assert m["repaired_rate"] == 0.5
    assert m["skipped"] == 1
