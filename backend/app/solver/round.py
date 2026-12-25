"""方案分析：单阶段求解（OR-Tools CP-SAT）。

纯计算模块：输入是普通数据结构（可整体存进分析记录，原样重放），不依赖数据库。

- 本阶段资源（预算、人天、活动场次、深度项）和每个动作的次数上限都是本轮硬上限，系统不做减法、不算累计；
- 候选（动作, 客户）由服务层按关卡和目标给出，每家客户本次最多一个动作；
- 三种目标，逐级求解，每一级把上一级的最优值固定住再求下一级：
  筛选意向：① 覆盖客户数最多 ② 「还不确定」的维度数合计最多 ③ 预算尽量用满；
  推进商机、促成成交：① 客户得分合计最高 ② 预算尽量用满；
- 最后按固定的客户编号、动作编号顺序唯一破平：编号靠前的优先排上。
成本按 0.01 万元取整计算。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ortools.sat.python import cp_model

GOALS = {"screen": "筛选意向", "advance": "推进商机", "close": "促成成交"}
RESOURCES = {  # id: (名称, 单位, 小数位)
    "budget_wan": ("预算", "万元", 2),
    "person_days": ("人天", "人天", 2),
    "event_cap": ("活动场次", "场", 0),
    "deep_cap": ("深度评估/培训", "次", 0),
}
CATEGORY_RESOURCE = {"EVENT": "event_cap", "DEEP": "deep_cap"}
SCORE_SCALE = 1000
COST_SCALE = 100  # 0.01 万元


@dataclass
class RoundAction:
    id: str
    name: str
    segment_id: str
    category: str  # EVENT / DEEP
    unit_cost_wan: float
    unit_person_days: float
    count_cap: int | None = None


@dataclass
class RoundCandidate:
    action_id: str
    customer_id: str
    score: float  # 客户得分（八个维度相加 × 客群权重，下一步承诺只取本动作）
    unknown: int = 0  # 「还不确定」（等级为 0）的维度数，只用于筛选意向


@dataclass
class RoundInput:
    goal: str
    resources: dict[str, float | None]  # budget_wan / person_days / event_cap / deep_cap；None 表示不设上限
    actions: list[RoundAction]
    candidates: list[RoundCandidate]
    time_limit_seconds: float = 5.0
    extra: dict = field(default_factory=dict)  # 不参与求解，只随输入存档


def use_of(a: RoundAction) -> dict[str, float]:
    out = {"budget_wan": a.unit_cost_wan, "person_days": a.unit_person_days}
    if a.category in CATEGORY_RESOURCE:
        out[CATEGORY_RESOURCE[a.category]] = 1
    return out


def _ticks(rid: str, v: float) -> int:
    return int(round(v * 10 ** RESOURCES[rid][2]))


def _fmt(rid: str, v: float) -> str:
    return f"{v:g} {RESOURCES[rid][1]}"


def _solver(inp: RoundInput) -> cp_model.CpSolver:
    s = cp_model.CpSolver()
    s.parameters.max_time_in_seconds = inp.time_limit_seconds
    s.parameters.num_workers = 1  # 规模小，单线程保证结果可复现
    s.parameters.random_seed = 0
    return s


def solve_round(inp: RoundInput) -> dict[str, Any]:
    actions = {a.id: a for a in inp.actions}
    cands = sorted((c for c in inp.candidates if c.action_id in actions), key=lambda c: (c.customer_id, c.action_id))
    model = cp_model.CpModel()
    x = {(c.action_id, c.customer_id): model.NewBoolVar(f"x_{c.action_id}_{c.customer_id}") for c in cands}
    by_customer: dict[str, list] = {}
    for (aid, cid), v in x.items():
        by_customer.setdefault(cid, []).append(v)
    for vs in by_customer.values():
        model.Add(sum(vs) <= 1)  # 每家客户本次最多一个动作
    for rid in RESOURCES:
        cap = inp.resources.get(rid)
        if cap is None:
            continue
        model.Add(sum(_ticks(rid, use_of(actions[aid]).get(rid, 0)) * v for (aid, _), v in x.items()) <= _ticks(rid, cap))
    for a in inp.actions:
        if a.count_cap is not None:
            model.Add(sum(v for (aid, _), v in x.items() if aid == a.id) <= int(a.count_cap))

    info = {(c.action_id, c.customer_id): c for c in cands}
    cost = sum(int(round(actions[aid].unit_cost_wan * COST_SCALE)) * v for (aid, _), v in x.items())
    if inp.goal == "screen":
        levels = [
            ("覆盖客户数", sum(x.values()), 1),
            ("还不确定的维度数合计", sum(info[k].unknown * v for k, v in x.items()), 1),
            ("花费（万元）", cost, COST_SCALE),
        ]
    else:
        levels = [
            ("客户得分合计", sum(int(round(info[k].score * SCORE_SCALE)) * v for k, v in x.items()), SCORE_SCALE),
            ("花费（万元）", cost, COST_SCALE),
        ]

    stages = []
    solver = _solver(inp)
    status = cp_model.OPTIMAL
    if x:
        for name, expr, scale in levels:
            model.Maximize(expr)
            status = solver.Solve(model)
            if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
                break
            best = int(round(solver.ObjectiveValue()))
            stages.append({"name": name, "value": round(best / scale, 3), "status": solver.StatusName(status)})
            model.Add(expr == best)
        if status in (cp_model.OPTIMAL, cp_model.FEASIBLE):
            # 唯一破平：按客户编号、动作编号顺序，能排上的编号靠前者优先
            model.ClearObjective()
            fixed = []
            chosen = {k for k, v in x.items() if solver.Value(v)}
            for k in sorted(x, key=lambda k: (k[1], k[0])):
                v = x[k]
                if k in chosen:
                    fixed.append(v)
                    continue
                model.ClearAssumptions()
                model.AddAssumptions([*fixed, v])
                st = solver.Solve(model)
                if st in (cp_model.OPTIMAL, cp_model.FEASIBLE):
                    fixed.append(v)
                    chosen = {kk for kk, vv in x.items() if solver.Value(vv)}
                else:
                    fixed.append(v.Not())
            model.ClearAssumptions()
            model.AddAssumptions(fixed)
            status = solver.Solve(model)
    feasible = status in (cp_model.OPTIMAL, cp_model.FEASIBLE)
    picked = [k for k in sorted(x, key=lambda k: (k[1], k[0])) if feasible and solver.Value(x[k])]

    items = []
    for aid, cid in picked:
        a, c = actions[aid], info[(aid, cid)]
        items.append({"action_id": aid, "action_name": a.name, "category": a.category, "segment_id": a.segment_id,
                      "customer_id": cid, "unit_cost_wan": a.unit_cost_wan, "unit_person_days": a.unit_person_days,
                      "use": use_of(a), "score": round(c.score, 3), "unknown": c.unknown})
    usage = {}
    for rid, (name, unit, dec) in RESOURCES.items():
        used = round(sum(it["use"].get(rid, 0) for it in items), dec)
        cap = inp.resources.get(rid)
        usage[rid] = {"label": name, "unit": unit, "used": int(used) if dec == 0 else used, "cap": cap,
                      "remaining": None if cap is None else round(cap - used, dec)}
    counts = []
    for a in inp.actions:
        n = sum(it["action_id"] == a.id for it in items)
        if n or any(c.action_id == a.id for c in cands):
            counts.append({"action_id": a.id, "name": a.name, "count": n, "cap": a.count_cap})
    out = {
        "goal": inp.goal, "goal_label": GOALS.get(inp.goal, inp.goal),
        "status": "NO_CANDIDATE" if not x else solver.StatusName(status), "feasible": feasible,
        "stages": stages, "items": items, "usage": usage, "action_counts": counts,
        "totals": {
            "customers": len(items),
            "score": round(sum(it["score"] for it in items), 3),
            "unknown": sum(it["unknown"] for it in items),
            "cost_wan": round(sum(it["unit_cost_wan"] for it in items), 2),
            "person_days": round(sum(it["unit_person_days"] for it in items), 2),
        },
        "candidates": len(cands),
    }
    out["unspent"] = unspent(inp, cands, items, usage)
    return out


def unspent(inp: RoundInput, cands: list[RoundCandidate], items: list[dict], usage: dict) -> dict:
    """预算没花完的原因：哪项上限先满，或没有更多过关客户。"""
    budget = usage["budget_wan"]
    left = budget["remaining"]
    if left is None or left <= 1e-9:
        return {"amount": 0, "reasons": []}
    actions = {a.id: a for a in inp.actions}
    covered = {it["customer_id"] for it in items}
    count = {}
    for it in items:
        count[it["action_id"]] = count.get(it["action_id"], 0) + 1
    rest = [c for c in cands if c.customer_id not in covered]
    if not cands:
        return {"amount": left, "reasons": ["没有过关的客户可投"]}
    if not rest:
        return {"amount": left, "reasons": ["过关的客户都已排上，没有更多可投的客户"]}
    blocks: dict[str, list[str]] = {}
    for c in rest:
        a = actions[c.action_id]
        need = use_of(a)
        hit = []
        for rid, amount in need.items():
            rem = usage[rid]["remaining"]
            if rem is not None and amount > rem + 1e-9:
                hit.append(rid)
        if a.count_cap is not None and count.get(a.id, 0) >= a.count_cap:
            hit.append(f"cap:{a.id}")
        for h in hit or ["other"]:
            blocks.setdefault(h, []).append(c.customer_id)
    reasons = []
    for key, cids in blocks.items():
        names = "、".join(sorted(set(cids)))
        if key == "other":
            reasons.append(f"{names} 单独都放得下，但和已排的客户一起放不下（资源组合用满）")
        elif key.startswith("cap:"):
            aid = key[4:]
            reasons.append(f"{aid} {actions[aid].name}已到本轮次数上限 {actions[aid].count_cap} 次，{names} 排不上")
        else:
            u = usage[key]
            reasons.append(f"{u['label']}先用满（剩 {_fmt(key, u['remaining'])}），{names} 排不上")
    return {"amount": left, "reasons": reasons}
