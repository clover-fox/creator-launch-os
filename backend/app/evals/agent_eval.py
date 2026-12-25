"""AI 决策助手评测。

检查（确定性为主）：
1. 工具调用：该调的工具是否调了
2. 场景参数：助手建的场景改动是否与问题一致
3. 数字溯源：回答中的每个数字、客户/动作编号，必须出现在问题或工具返回结果中
4. 关键结论：必须出现的关键词
5. （可选 --judge）评审模型列出不被工具结果支持的说法，供人工核对

用法（在 backend/ 目录）：
    ../.venv/bin/python -m app.evals.agent_eval --workers 4 --repeat 2 --judge --label 说明

每个样本在独立进程、独立临时库中运行，互不影响。
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import tempfile
import time
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any

from ..ai.grounding import ids_in, numbers_in, ungrounded  # noqa: F401
from ..config import BACKEND_ROOT

EVAL_DIR = BACKEND_ROOT / "data" / "eval"

def subset_match(expected: Any, actual: Any) -> bool:
    """expected 是 actual 的子集（字典递归；列表中每个期望元素都能在实际列表中找到匹配）。"""
    if isinstance(expected, dict):
        return isinstance(actual, dict) and all(k in actual and subset_match(v, actual[k]) for k, v in expected.items())
    if isinstance(expected, list):
        return isinstance(actual, list) and all(any(subset_match(e, a) for a in actual) for e in expected)
    if isinstance(expected, (int, float)) and isinstance(actual, (int, float)) and not isinstance(expected, bool):
        return abs(float(expected) - float(actual)) < 1e-9
    return expected == actual


def score(case: dict, rec: dict) -> dict:
    tools = [t["name"] for t in rec["tool_calls"]]
    checks: dict[str, Any] = {}
    if case.get("expect_tools"):
        missing = [t for t in case["expect_tools"] if t not in tools]
        checks["tools"] = {"ok": not missing, "missing": missing}
    if case.get("expect_tools_any"):
        checks["tools_any"] = {"ok": any(t in tools for t in case["expect_tools_any"])}
    if case.get("expect_try") is not None:
        tries = [t["args"] for t in rec["tool_calls"] if t["name"] == "try_analysis"]
        ok = any(subset_match(case["expect_try"], args) for args in tries)
        checks["try"] = {"ok": ok, "calls": tries}
    if case.get("must_include_any"):
        miss = [grp for grp in case["must_include_any"] if not any(w in rec["answer"] for w in grp)]
        checks["keywords"] = {"ok": not miss, "missing": miss}
    sources = case["question"] + "\n" + "\n".join(t["content"] for t in rec["tool_results"])
    ug = ungrounded(rec["answer"], sources)
    checks["grounding"] = {"ok": not ug["numbers"] and not ug["ids"], **ug}
    passed = all(c["ok"] for c in checks.values())
    return {"passed": passed, "checks": checks}


# ---------------- 评审模型（辅助） ----------------

JUDGE_SYSTEM = """你是严格的事实核对员。给你：用户问题、系统工具返回的原始数据、AI 助手的回答。
逐句检查回答，找出【不被工具数据支持或与之矛盾】的说法，重点关注：
1. 把"后续60天"的变化说成"首轮"，或反之
2. 客户事实（证据等级、风险、竞品、预算、联系人）与数据不符或数据中没有
3. 自行计算或编造的数字、百分比
4. 说某动作被删除/新增，但数据中没有这个变化
只输出 JSON：{"issues":[{"claim":"回答中的原话","problem":"为什么不被支持"}]}。没有问题时 issues 为空列表。不要挑措辞，只查事实。"""


def judge(question: str, tool_text: str, answer: str) -> list[dict]:
    from pydantic import BaseModel

    from ..ai.llm import chat_json

    class Issue(BaseModel):
        claim: str
        problem: str

    class Out(BaseModel):
        issues: list[Issue]

    user = f"【问题】\n{question}\n\n【工具数据】\n{tool_text[:30000]}\n\n【助手回答】\n{answer}"
    out, _ = chat_json("judge", JUDGE_SYSTEM, user, Out)
    return [i.model_dump() for i in out.issues]


# ---------------- 运行 ----------------

_INIT = {}


def _worker_init(profile: str) -> None:
    from ..config import get_config, set_profile

    set_profile(profile)
    cfg = get_config()
    fd, path = tempfile.mkstemp(prefix="lc_agent_eval_", suffix=".db")
    os.close(fd)
    cfg.database.url = f"sqlite:////{path.lstrip('/')}"
    _INIT["db"] = path
    from ..ai import llm

    llm.LOG_ENABLED = False


def _run_one(job: tuple[dict, int, bool]) -> dict:
    case, rep, use_judge = job
    from sqlmodel import Session

    from ..ai.agent import run_agent
    from ..db import get_engine, reset_db
    from ..services.sample import load_sample

    reset_db()
    rec: dict[str, Any] = {"case_id": case["id"], "topic": case["topic"], "repeat": rep, "tool_calls": [], "tool_results": [], "answer": ""}
    started = time.time()
    try:
        with Session(get_engine()) as s:
            load_sample(s)
            for ev in run_agent(s, [], case["question"], include_results=True):
                if ev["type"] == "tool_call":
                    rec["tool_calls"].append({"name": ev["name"], "args": ev["args"]})
                elif ev["type"] == "tool_result":
                    rec["tool_results"].append({"name": ev["name"], "content": ev.get("content", "")})
                elif ev["type"] == "answer":
                    rec["answer"] = ev["content"]
                elif ev["type"] == "grounding":
                    rec["guard"] = ev
        rec["latency_s"] = round(time.time() - started, 1)
        rec["score"] = score(case, rec)
        if use_judge:
            try:
                rec["judge"] = judge(case["question"], "\n".join(t["content"] for t in rec["tool_results"]), rec["answer"])
            except Exception as e:  # noqa: BLE001
                rec["judge_error"] = str(e)
    except Exception as e:  # noqa: BLE001
        rec["error"] = str(e)
        rec["latency_s"] = round(time.time() - started, 1)
    return rec


def aggregate(runs: list[dict]) -> dict:
    ok = [r for r in runs if not r.get("error")]

    def rate(key):
        xs = [r["score"]["checks"][key]["ok"] for r in ok if key in r["score"]["checks"]]
        return (round(sum(xs) / len(xs), 4), len(xs)) if xs else (None, 0)

    judged = [r for r in ok if "judge" in r]
    lat = [r["latency_s"] for r in ok]
    steps = [len(r["tool_calls"]) for r in ok]
    return {
        "runs": len(runs),
        "errors": len(runs) - len(ok),
        "pass_rate": round(sum(r["score"]["passed"] for r in ok) / len(ok), 4) if ok else None,
        "tools": rate("tools"),
        "tools_any": rate("tools_any"),
        "try": rate("try"),
        "keywords": rate("keywords"),
        "grounding": rate("grounding"),
        "guard_revised": sum(1 for r in ok if r.get("guard", {}).get("revised")),
        "judged": len(judged),
        "judge_clean_rate": round(sum(not r["judge"] for r in judged) / len(judged), 4) if judged else None,
        "latency_p50_s": round(statistics.median(lat), 1) if lat else None,
        "latency_max_s": round(max(lat), 1) if lat else None,
        "avg_tool_calls": round(sum(steps) / len(steps), 1) if steps else None,
    }


def render(report: dict) -> str:
    m = report["metrics"]
    pct = lambda v: "-" if v is None else f"{v * 100:.1f}%"  # noqa: E731
    pr = lambda t: f"{pct(t[0])}（{t[1]}）"  # noqa: E731
    lines = [
        f"# AI 决策助手评测报告 · {report['label']}",
        "",
        f"- 时间：{report['time']}；模型：{report['model']}；样本 {report['cases']} 条 × {report['repeat']} 次；墙钟 {report['wall_s']}s",
        "",
        "## 核心指标",
        "",
        "| 指标 | 通过率（判定数） | 说明 |",
        "|---|---|---|",
        f"| **整体通过** | **{pct(m['pass_rate'])}** | 以下各项全部通过 |",
        f"| **数字/编号溯源** | **{pr(m['grounding'])}** | 回答中的数字、客户/动作编号都能在问题或工具结果中找到 |",
        f"| 试算参数正确 | {pr(m['try'])} | 助手试算（try_analysis）用的目标、日期、资源与问题一致 |",
        f"| 必调工具 | {pr(m['tools'])} | |",
        f"| 至少调一个相关工具 | {pr(m['tools_any'])} | |",
        f"| 关键结论 | {pr(m['keywords'])} | |",
        f"| 评审模型未发现问题 | {pct(m['judge_clean_rate'])}（{m['judged']}） | 辅助参考，需人工核对 |",
        f"| 耗时 | 中位 {m['latency_p50_s']}s，最长 {m['latency_max_s']}s；平均工具调用 {m['avg_tool_calls']} 次 | |",
        f"| 护栏触发修正 | {m.get('guard_revised', 0)} 次 | 首次回答有找不到出处的数字，已让模型重写 |",
        f"| 调用失败 | {m['errors']} | |",
        "",
        "## 明细",
        "",
    ]
    for r in report["runs"]:
        head = f"### {r['case_id']}·{r['repeat']} {r['topic']}"
        if r.get("error"):
            lines += [head, f"- 调用失败：{r['error']}", ""]
            continue
        sc = r["score"]
        flag = "✅" if sc["passed"] else "❌"
        lines.append(f"{head} {flag}（{r['latency_s']}s）")
        lines.append(f"- 工具：{' → '.join(t['name'] for t in r['tool_calls']) or '无'}")
        if r.get("guard", {}).get("revised"):
            lines.append(f"- 护栏修正：首次回答中 {'、'.join(r['guard']['revised'])} 无出处，已重写")
        for k, c in sc["checks"].items():
            if not c["ok"]:
                detail = {kk: vv for kk, vv in c.items() if kk != "ok"}
                lines.append(f"- **{k} 未通过**：`{json.dumps(detail, ensure_ascii=False)[:300]}`")
        for i in r.get("judge", []):
            lines.append(f"- 评审：「{i['claim'][:80]}」— {i['problem'][:120]}")
        lines.append("")
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description="AI 决策助手评测")
    parser.add_argument("--profile", default="dev")
    parser.add_argument("--cases", default=str(EVAL_DIR / "agent_cases.json"))
    parser.add_argument("--only", default="")
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--judge", action="store_true", help="启用评审模型列出不被支持的说法")
    parser.add_argument("--label", default="baseline")
    args = parser.parse_args()

    from ..config import get_config, set_profile

    set_profile(args.profile)
    cfg = get_config()
    cases = json.loads(Path(args.cases).read_text(encoding="utf-8"))["cases"]
    if args.only:
        keep = set(args.only.split(","))
        cases = [c for c in cases if c["id"] in keep]
    jobs = [(c, rep, args.judge) for rep in range(args.repeat) for c in cases]
    print(f"运行 {len(jobs)} 次对话，并发 {args.workers} ……", flush=True)
    t0 = time.time()
    with ProcessPoolExecutor(max_workers=args.workers, initializer=_worker_init, initargs=(args.profile,)) as pool:
        runs = list(pool.map(_run_one, jobs))
    runs.sort(key=lambda r: (r["case_id"], r["repeat"]))
    report = {
        "label": args.label,
        "time": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "model": cfg.llm.providers[cfg.llm.default_provider].model,
        "cases": len(cases),
        "repeat": args.repeat,
        "wall_s": round(time.time() - t0, 1),
        "metrics": aggregate(runs),
        "runs": runs,
    }
    out = EVAL_DIR / "results"
    out.mkdir(parents=True, exist_ok=True)
    stem = f"{datetime.now().strftime('%Y%m%d-%H%M%S')}_agent_{args.label}"
    (out / f"{stem}.json").write_text(json.dumps(report, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    md = render(report)
    (out / f"{stem}.md").write_text(md, encoding="utf-8")
    print(md)
    print(f"结果：{out / stem}.md")


if __name__ == "__main__":
    main()
