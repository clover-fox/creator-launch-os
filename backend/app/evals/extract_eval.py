"""证据抽取与分级评测（客户分级口径）。

用法（在 backend/ 目录）：
    ../.venv/bin/python -m app.evals.extract_eval --workers 5
    ../.venv/bin/python -m app.evals.extract_eval --only E04,E13 --repeat 3 --label 改提示词后

评测不写业务库：使用内存数据库加载客户分级样本（2026-11-18 回放），关闭调用日志。
每条纪要按样本标注的客户，走与线上录入相同的两次独立抽取（app.ai.extract.extraction_runs）
和规则校验（Engine.judge_note），不落库。

样本按四类信号标注允许的等级（推进 / 采购 / 需求 / 风险）。客户分级的维度按下面的对应关系
折算回这四类后打分（见 fold）：
- 推进 ← M（下一步承诺，取各动作最高）：3 已核实、2 已约定、1 仅意向、0 待核；
- 采购 ← P（决策路径）与 B（预算采购）：P2 或 B≥2 已核实，P1 或 B1 仅意向，0 待核；
- 需求 ← N：≥2 已核实，1 仅意向，0 待核；
- 风险 ← 任一维度为负（C 竞争与限制，或其他维度 -1）：C-1 仅意向，其余已约定。
没有该类说法记"无"。

结果写入 data/eval/results/<时间>_<标签>.json 和同名 .md。
"""

from __future__ import annotations

import argparse
import json
import statistics
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from pathlib import Path
from typing import Any

from ..config import BACKEND_ROOT

RANK = {"ABSENT": 0, "PENDING": 1, "INTENT": 2, "COMMITTED": 3, "VERIFIED": 4}
LABEL = {"ABSENT": "无", "PENDING": "待核", "INTENT": "仅意向", "COMMITTED": "已约定", "VERIFIED": "已核实"}
TYPE_LABEL = {"ENGAGEMENT": "推进", "PURCHASE": "采购", "NEED": "需求", "RISK": "风险"}
EVAL_DIR = BACKEND_ROOT / "data" / "eval"


# ---------------- 折算与打分（纯函数，可单测） ----------------


def fold(items: list[dict]) -> dict[str, str]:
    """客户分级的说法 [{dim, value}] → 四类信号各自的最高等级。"""
    out: dict[str, str] = {}

    def put(t, lv):
        if RANK[lv] > RANK.get(out.get(t, "ABSENT"), 0):
            out[t] = lv

    for it in items:
        dim, v = it.get("dim"), int(it.get("value") or 0)
        if v < 0:
            put("RISK", "INTENT" if dim == "C" and v == -1 else "COMMITTED")
            continue
        if dim == "C":
            continue
        if dim == "M":
            put("ENGAGEMENT", {3: "VERIFIED", 2: "COMMITTED", 1: "INTENT"}.get(v, "PENDING"))
        elif dim == "P":
            put("PURCHASE", {2: "VERIFIED", 1: "INTENT"}.get(v, "PENDING"))
        elif dim == "B":
            put("PURCHASE", "VERIFIED" if v >= 2 else "INTENT" if v == 1 else "PENDING")
        elif dim == "N":
            put("NEED", "VERIFIED" if v >= 2 else "INTENT" if v == 1 else "PENDING")
    return out


def score_entry(claims: dict[str, list[str]], final: list[dict], raw: list[dict]) -> list[dict]:
    """一个客户的判定点。final 为规则校验后的结果，raw 为模型两次抽取的原始说法（用于看规则拦下了多少）。"""
    pred_all, raw_all = fold(final), fold(raw)
    out = []
    for ctype, allowed in claims.items():
        pred, raw_pred = pred_all.get(ctype, "ABSENT"), raw_all.get(ctype, "ABSENT")
        hi = max(RANK[a] for a in allowed)
        lo = min(RANK[a] for a in allowed)
        at_risk = hi <= RANK["INTENT"]  # 正确答案最多是"仅意向"，存在被误判为事实的风险
        fact_over = at_risk and RANK[pred] >= RANK["COMMITTED"]
        raw_over = at_risk and RANK[raw_pred] >= RANK["COMMITTED"]
        out.append({
            "type": ctype, "allowed": allowed, "pred": pred, "raw": raw_pred, "scored": True,
            "correct": pred in allowed, "over": RANK[pred] > hi, "under": RANK[pred] < lo,
            "fact_over": fact_over, "at_risk": at_risk,
            "caught": raw_over and not fact_over,  # 模型原话判成事实，规则校验降回来了
            "raw_fact_over": raw_over,
            "evidence": [{"dim": x.get("dim"), "value": x.get("value"), "quote": x.get("quote", "")} for x in final
                         if x.get("value")],
        })
    return out


def score_case(case: dict, per_customer: dict[str, dict]) -> dict:
    """per_customer：{客户编号: {"final": [...], "raw": [...]}}，按样本里每个期望客户分别录入的结果。"""
    results = []
    for exp in case["expect"]:
        cid = runnable_customer(exp["customer_ids"])
        got = per_customer.get(cid) if cid else None
        entry = {"customer_ids": exp["customer_ids"], "customer_id": cid, "matched": got is not None, "claims": []}
        if got is not None:
            entry["claims"] = score_entry(exp["claims"], got["final"], got["raw"])
        results.append(entry)
    return {"expect": results}


def runnable_customer(ids: list) -> str | None:
    """客户分级录入必须先选客户：取样本标注的第一个客户编号；只标了“无法确定客户”的样本不适用。"""
    return next((i for i in ids if i), None)


def aggregate(runs: list[dict]) -> dict[str, Any]:
    ok = [r for r in runs if not r.get("error") and not r.get("skipped")]
    claims = [c for r in ok for e in r["score"]["expect"] for c in e["claims"]]
    scored = [c for c in claims if c["scored"]]
    at_risk = [c for c in scored if c["at_risk"]]
    fact_over = [c for c in scored if c["fact_over"]]
    raw_over = [c for c in scored if c["raw_fact_over"]]
    lat = [r["latency_s"] for r in ok]

    def rate(a, b):
        return round(a / b, 4) if b else None

    by_type = {}
    for t in TYPE_LABEL:
        sc = [c for c in scored if c["type"] == t]
        by_type[t] = {
            "n": len(sc),
            "accuracy": rate(sum(c["correct"] for c in sc), len(sc)),
            "over": rate(sum(c["over"] for c in sc), len(sc)),
            "under": rate(sum(c["under"] for c in sc), len(sc)),
        }
    return {
        "runs": len(runs),
        "errors": sum(1 for r in runs if r.get("error")),
        "skipped": sum(1 for r in runs if r.get("skipped")),
        "claims_scored": len(scored),
        "claim_accuracy": rate(sum(c["correct"] for c in scored), len(scored)),
        "fact_overclaim_rate": rate(len(fact_over), len(at_risk)),
        "fact_overclaim_count": len(fact_over),
        "raw_overclaim_rate": rate(len(raw_over), len(at_risk)),
        "fact_overclaim_caught": sum(c["caught"] for c in scored),
        "over_rate": rate(sum(c["over"] for c in scored), len(scored)),
        "under_rate": rate(sum(c["under"] for c in scored), len(scored)),
        "by_type": by_type,
        "repaired_rate": rate(sum(any(m.get("repaired") for m in r["meta"]) for r in ok), len(ok)),
        "failed_after_repair": sum(1 for r in runs if r.get("error", "").startswith("模型输出多次未通过校验")),
        "latency_p50_s": round(statistics.median(lat), 1) if lat else None,
        "latency_max_s": round(max(lat), 1) if lat else None,
    }


# ---------------- 运行 ----------------


def _run_one(case: dict, rep: int, eng, customers: dict, today: date) -> dict:
    """eng：样本库的规则引擎；customers：{编号: (编号, 客群)}。线程里不碰数据库。"""
    from types import SimpleNamespace

    from ..ai.extract import extraction_runs
    from ..rules.qualification import Note

    started = time.time()
    rec: dict[str, Any] = {"case_id": case["id"], "trap": case["trap"], "repeat": rep}
    ids = [cid for exp in case["expect"] if (cid := runnable_customer(exp["customer_ids"]))]
    if not ids:
        rec.update(skipped="样本只标了“无法确定客户”；客户分级录入须先选客户，本条不适用")
        return rec
    fact_date = date.fromisoformat(case["source_date"]) if case.get("source_date") else None
    channel = {"销售周报": "reported", "其他": "reported", "邮件": "written", "门店回复": "written"}.get(case["source_type"], "oral")
    per_customer, metas = {}, []
    try:
        for cid in dict.fromkeys(ids):
            segment = customers[cid][1]
            day = fact_date or today
            runs, meta = extraction_runs(eng, SimpleNamespace(id=cid), case["text"], day, channel)
            note = Note(f"{case['id']}-{rep}-{cid}", cid, case["source_type"], day, case["text"],
                        channel=channel, reported=channel == "reported", segment_id=segment)
            judged = eng.judge_note(note, runs)
            per_customer[cid] = {
                "final": [{"dim": j.dim, "key": j.key, "value": j.value, "quote": j.quote, "checks": j.checks}
                          for j in judged if j.kind == "dim"],
                "raw": [{"dim": c.dim, "value": c.value} for run in runs for c in run
                        if c.kind == "dim" and (not c.subject or c.subject in ("未知", cid))],
            }
            metas += meta
        rec.update(preds=per_customer, meta=metas, score=score_case(case, per_customer))
    except Exception as e:  # noqa: BLE001
        rec["error"] = str(e)
    rec["latency_s"] = round(time.time() - started, 1)
    return rec


def render_markdown(report: dict) -> str:
    m = report["metrics"]
    pct = lambda v: "-" if v is None else f"{v * 100:.1f}%"  # noqa: E731
    lines = [
        f"# 证据抽取评测报告（客户分级） · {report['label']}",
        "",
        f"- 时间：{report['time']}；模型：{report['model']}；样本 {report['cases']} 条 × {report['repeat']} 次",
        f"- 提示词版本指纹：`{report['prompt_hash']}`",
        "",
        "## 核心指标",
        "",
        "| 指标 | 数值 | 说明 |",
        "|---|---|---|",
        f"| **意向误判为事实率** | **{pct(m['fact_overclaim_rate'])}**（{m['fact_overclaim_count']} 次） | 正确答案最多\"仅意向\"，校验后仍判成\"已约定/已核实\" |",
        f"| 模型原话误判为事实率 | {pct(m['raw_overclaim_rate'])} | 规则校验前；被规则降回 {m['fact_overclaim_caught']} 次 |",
        f"| 等级准确率 | {pct(m['claim_accuracy'])} | 共 {m['claims_scored']} 个判定点 |",
        f"| 高判率 / 低判率 | {pct(m['over_rate'])} / {pct(m['under_rate'])} | 低判偏保守，可接受；高判需关注 |",
        f"| 不适用样本 | {m['skipped']} 次 | 只标了“无法确定客户”，客户分级录入须先选客户 |",
        f"| 修复重试触发率 | {pct(m['repaired_rate'])} | 修复后仍失败 {m['failed_after_repair']} 次，其他错误 {m['errors'] - m['failed_after_repair']} 次 |",
        f"| 耗时 | 中位 {m['latency_p50_s']}s，最长 {m['latency_max_s']}s | |",
        "",
        "## 分类型",
        "",
        "| 类型 | 判定点 | 准确率 | 高判 | 低判 |",
        "|---|---|---|---|---|",
    ]
    for t, v in m["by_type"].items():
        lines.append(f"| {TYPE_LABEL[t]} | {v['n']} | {pct(v['accuracy'])} | {pct(v['over'])} | {pct(v['under'])} |")
    lines += ["", "## 未通过的判定", "", "| 样本 | 陷阱 | 客户 | 类型 | 允许 | 模型 | 问题 | 引用 |", "|---|---|---|---|---|---|---|---|"]
    for r in report["runs"]:
        if r.get("skipped"):
            continue
        if r.get("error"):
            lines.append(f"| {r['case_id']} | {r['trap']} | | | | | 调用失败：{r['error'][:60]} | |")
            continue
        for e in r["score"]["expect"]:
            ids = "/".join(str(i) for i in e["customer_ids"])
            if not e["matched"]:
                lines.append(f"| {r['case_id']} | {r['trap']} | {ids} | | | | 客户未匹配 | |")
                continue
            for c in e["claims"]:
                if c["correct"]:
                    continue
                kind = "**误判为事实**" if c["fact_over"] else ("高判" if c["over"] else "低判")
                quote = "；".join(x["quote"] for x in c["evidence"])[:50]
                lines.append(
                    f"| {r['case_id']} | {r['trap']} | {ids} | {TYPE_LABEL[c['type']]} | "
                    f"{'/'.join(LABEL[a] for a in c['allowed'])} | {LABEL[c['pred']]} | {kind} | {quote} |"
                )
    return "\n".join(lines) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description="证据抽取与分级评测（客户分级口径）")
    parser.add_argument("--profile", default="dev")
    parser.add_argument("--cases", default=str(EVAL_DIR / "extract_cases.json"))
    parser.add_argument("--only", default="", help="只跑指定样本，逗号分隔，如 E04,E13")
    parser.add_argument("--repeat", type=int, default=1, help="每条样本重复次数，用于看稳定性")
    parser.add_argument("--workers", type=int, default=5)
    parser.add_argument("--label", default="baseline")
    args = parser.parse_args()

    from ..config import get_config, set_profile

    set_profile(args.profile)
    cfg = get_config()
    cfg.database.url = "sqlite://"  # 评测使用内存库

    from sqlmodel import Session, select

    from ..ai import llm
    from ..ai.extract import SYSTEM
    from ..db import get_engine, reset_db
    from ..models import Customer
    from ..services import qualification as qual
    from ..services.sample import load_sample

    llm.LOG_ENABLED = False
    reset_db()
    with Session(get_engine()) as s:
        load_sample(s)  # 客户分级样本：规则、客户、2026-11-18 回放证据
        eng = qual.engine(s)
        today = qual.clock(s)
        customers = {c.id: (c.id, c.segment_id) for c in s.exec(select(Customer)).all()}

    data = json.loads(Path(args.cases).read_text(encoding="utf-8"))
    cases = data["cases"]
    if args.only:
        keep = set(args.only.split(","))
        cases = [c for c in cases if c["id"] in keep]

    jobs = [(c, rep) for rep in range(args.repeat) for c in cases]
    print(f"运行 {len(jobs)} 次调用（{len(cases)} 条 × {args.repeat}），并发 {args.workers} ……", flush=True)
    t0 = time.time()
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        runs = list(pool.map(lambda j: _run_one(j[0], j[1], eng, customers, today), jobs))
    runs.sort(key=lambda r: (r["case_id"], r["repeat"]))

    import hashlib

    prov = cfg.llm.providers[cfg.llm.default_provider]
    report = {
        "label": args.label,
        "time": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "model": prov.model,
        "prompt_hash": hashlib.sha1(SYSTEM.encode()).hexdigest()[:8],
        "cases": len(cases),
        "repeat": args.repeat,
        "wall_s": round(time.time() - t0, 1),
        "metrics": aggregate(runs),
        "runs": runs,
    }
    out_dir = EVAL_DIR / "results"
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = f"{datetime.now().strftime('%Y%m%d-%H%M%S')}_{args.label}"
    (out_dir / f"{stem}.json").write_text(json.dumps(report, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    md = render_markdown(report)
    (out_dir / f"{stem}.md").write_text(md, encoding="utf-8")
    print(md)
    print(f"总耗时 {report['wall_s']}s；结果：{out_dir / stem}.md")


if __name__ == "__main__":
    main()
