"""资源方案求解（OR-Tools CP-SAT）。

纯计算模块：输入是普通数据结构，不依赖数据库，便于单测。

时间段：
- FIRST：首轮（第 1～30 天）
- LATER：后续（第 31～90 天）
时间窗是阶段的组合（FIRST / LATER / ALL=两者合计）。

资源、单位消耗和约束都来自基础数据，种类由代码定（要新增改代码）：
- 资源：四项标准资源（预算、人天、活动、深度）；
- 消耗：动作的单次成本、人天、类别对应的标准资源；
- 约束：资源上限、单项次数上限由基础数据转换为 sum（求和）/ count（计数）；
- 首轮核实预留（固定占用）读客户分级规则文件 rules.yaml。

候选（动作, 客户）由客户分级的预留关卡给出（qualification_pairs）：适用对象（总部 / 门店）和
前置动作都写在关卡里，求解器不再从基础数据读这两项。

目标：逐级求解，前一级的结果固定后再求下一级：
① 首轮客户得分总和最大；② 后 60 天客户得分总和最大；③ 花钱最少，再按客户编号排。
客户得分 = 这家客户八个维度的等级直接相加（不设权重），「下一步承诺」取这家客户对这个动作的那一项。
一家客户在一个时段只算一次分：做了多个动作的，按其中得分最高的那个计分。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ortools.sat.python import cp_model

PERIODS = ("FIRST", "LATER")
PERIOD_LABEL = {"FIRST": "首轮30天", "LATER": "后续60天"}
LEVEL_ORDER = {"VERIFIED": 4, "COMMITTED": 3, "INTENT": 2, "PENDING": 1, "NONE": 0}
LEVEL_LABEL = {"VERIFIED": "已核实", "COMMITTED": "已约定", "INTENT": "仅意向", "PENDING": "待核", "NONE": "无"}
CAP_LABEL = {
    "budget_wan": "预算(万元)",
    "person_days_cap": "人天",
    "event_cap": "活动场次",
    "deep_cap": "深度评估/培训",
}
CATEGORY_RESOURCES = {"EVENT": "event_cap", "DEEP": "deep_cap"}
BASE_WINDOWS = {"FIRST": ("首轮30天", ("FIRST",)), "ALL": ("90天", PERIODS), "LATER": ("后续60天", ("LATER",))}

SCALE = 10  # 成本按 0.1 精度转为整数（最后一级“花钱最少”）
VALUE_SCALE = 1000


@dataclass
class ResourceIn:
    id: str
    name: str
    unit: str
    decimals: int = 0


STANDARD_RESOURCES = (
    ResourceIn("budget_wan", "预算(万元)", "万元", 2),
    ResourceIn("person_days_cap", "人天", "人天", 2),
    ResourceIn("event_cap", "活动场次", "场", 0),
    ResourceIn("deep_cap", "深度评估/培训", "次", 0),
)


@dataclass
class LimitIn:
    id: str  # ALL / FIRST
    name: str
    budget_wan: float | None = None
    person_days_cap: float | None = None
    event_cap: int | None = None
    deep_cap: int | None = None


@dataclass
class ActionIn:
    id: str
    segment_id: str
    name: str
    category: str  # EVENT / DEEP
    unit_cost_wan: float
    unit_person_days: float
    count_cap: int | None = None
    enabled: bool = True
    allowed_periods: list[str] | None = None  # 复盘重排时只开放后 60 天


@dataclass
class CustomerIn:
    id: str
    segment_id: str
    score: float
    engagement: str = "NONE"
    purchase: str = "NONE"
    excluded: bool = False
    label: str = ""
    hold: str = ""  # 非空：主行动是归档、暂停或合规阻断，整家不进方案，这里写原因


@dataclass
class LockIn:
    action_id: str
    mode: str  # REQUIRE（至少 min_count 次）/ FORBID（禁止）/ MAX（至多 max_count 次）
    period: str | None = None  # FIRST / LATER / None 表示两个阶段合计
    customer_id: str | None = None
    min_count: int = 1
    max_count: int = 0


@dataclass
class ConstraintIn:
    id: str
    name: str
    operator: str  # sum / count
    window: str = "ALL"
    resource_id: str | None = None
    min: float | None = None
    max: float | None = None
    action_id: str | None = None
    customer_id: str | None = None
    segment_id: str | None = None
    category: str | None = None
    source: str = "limit"  # limit / action_cap

    @property
    def is_global(self) -> bool:
        return not (self.action_id or self.customer_id or self.segment_id or self.category)

    def matches(self, a: ActionIn, cid: str | None) -> bool:
        return (
            (self.action_id is None or self.action_id == a.id)
            and (self.customer_id is None or self.customer_id == cid)
            and (self.segment_id is None or self.segment_id == a.segment_id)
            and (self.category is None or self.category == a.category)
        )


@dataclass
class ReserveIn:
    id: str
    name: str
    period: str
    consumption: dict[str, float]
    release: str = ""


@dataclass
class PairValue:
    """（动作, 客户）的客户得分与说明。客户得分 = 八个维度等级直接相加，「下一步承诺」取这个动作的那一项。"""

    score: float = 0.0
    basis: list[str] = field(default_factory=list)
    pending: list[str] = field(default_factory=list)


@dataclass
class SolveInput:
    limits: dict[str, LimitIn]
    actions: list[ActionIn]
    customers: list[CustomerIn]
    locks: list[LockIn] = field(default_factory=list)
    cap_scope: str = "TOTAL"
    time_limit_seconds: float = 5.0
    segment_names: dict[str, str] = field(default_factory=dict)
    # 首轮已执行（复盘后重排时冻结）：[(action_id, customer_id)]；None 表示不冻结
    fixed_first: list[tuple[str, str]] | None = None
    reserves: list[ReserveIn] = field(default_factory=list)  # 首轮核实预留（rules.yaml）
    pair_values: dict[tuple[str, str], PairValue] = field(default_factory=dict)
    # 通过客户分级预留关卡的（动作, 客户）；None 表示不按关卡筛（只用于单测直接构造输入）
    qualification_pairs: list[tuple[str, str]] | None = None
    # 动作适用的（动作, 客户）：关卡的组织角色条件（org:hq / org:store）满足。不适用的组合不列入候选，
    # 也不算“被挡住”；None 表示同客群全部适用
    applicable: list[tuple[str, str]] | None = None
    # 资源账中已锁定 / 已发生的分配：[(action_id, customer_id, period)]，必须保留
    fixed_items: list[tuple[str, str, str]] = field(default_factory=list)
    # 资源账固定占用（实际与计划的差额、解约费）：{(period, resource_id): 用量}
    offsets: dict[tuple[str, str], float] = field(default_factory=dict)


# ---------- 资源、消耗与约束 ----------


def resource_map(inp: SolveInput) -> dict[str, ResourceIn]:
    return {r.id: r for r in STANDARD_RESOURCES}


def window_map(inp: SolveInput) -> dict[str, tuple[str, tuple[str, ...]]]:
    return dict(BASE_WINDOWS)


def consumption_of(a: ActionIn) -> dict[str, float]:
    out = {"budget_wan": a.unit_cost_wan, "person_days_cap": a.unit_person_days}
    if a.category in CATEGORY_RESOURCES:
        out[CATEGORY_RESOURCES[a.category]] = 1
    return {k: v for k, v in out.items() if v}


def all_constraints(inp: SolveInput) -> list[ConstraintIn]:
    """基础数据（资源上限、单项次数上限）转换为约束。"""
    out: list[ConstraintIn] = []
    for wid in ("FIRST", "ALL"):
        lim = inp.limits.get(wid)
        if not lim:
            continue
        for rid in CAP_LABEL:
            cap = getattr(lim, rid)
            if cap is not None:
                out.append(ConstraintIn(f"limit:{wid}:{rid}", f"{lim.name}{CAP_LABEL[rid]}", "sum", wid,
                                        resource_id=rid, max=cap, source="limit"))
    for a in inp.actions:
        if a.count_cap is not None:
            windows = ("FIRST", "LATER") if inp.cap_scope == "PHASE" else ("ALL",)
            for wid in windows:
                out.append(ConstraintIn(f"cap:{a.id}:{wid}", f"{a.id} 次数上限", "count", wid,
                                        max=a.count_cap, action_id=a.id, source="action_cap"))
    return out


def _ticks(value: float, res: ResourceIn) -> int:
    return int(round(value * 10**res.decimals))


def _i(x: float) -> int:
    return int(round(x * SCALE))


def candidate_pairs(inp: SolveInput) -> tuple[list[tuple[ActionIn, CustomerIn]], list[dict]]:
    """列出可行的（动作, 客户）组合，以及被关卡挡住的组合（用于解释）。"""
    pairs, blocked, _ = _candidates(inp)
    return pairs, blocked


def _candidates(inp: SolveInput):
    pairs: list[tuple[ActionIn, CustomerIn]] = []
    blocked: list[dict] = []
    periods_of: dict[tuple[str, str], tuple[str, ...]] = {}
    fixed = set(map(tuple, inp.fixed_first or []))
    fixed_items = {(a, c): p for a, c, p in inp.fixed_items}
    applicable = set(map(tuple, inp.applicable)) if inp.applicable is not None else None
    qualified = set(map(tuple, inp.qualification_pairs)) if inp.qualification_pairs is not None else None
    for a in inp.actions:
        forced_action = any(f[0] == a.id for f in fixed) or any(k[0] == a.id for k in fixed_items)
        if not a.enabled and not forced_action:
            continue
        allowed = tuple(p for p in PERIODS if a.allowed_periods is None or p in a.allowed_periods)
        for c in inp.customers:
            if c.segment_id != a.segment_id:
                continue
            key = (a.id, c.id)
            if applicable is not None and key not in applicable and key not in fixed and key not in fixed_items:
                continue
            if key in fixed or key in fixed_items:
                pairs.append((a, c))  # 已执行 / 已锁定的动作必须计入占用
                periods_of[key] = PERIODS
                continue
            reason = None
            pv = inp.pair_values.get(key)
            if not a.enabled:
                reason = "动作已停用"
            elif c.excluded:
                reason = "已人工排除"
            elif c.hold:
                reason = c.hold
            elif qualified is not None and key not in qualified:
                reason = "过关条件还不够：证据不足以先占名额（预留）"
            elif pv is None or pv.score <= 0:
                reason = "证据得分不大于 0，先核实"
            open_periods = list(allowed)
            if reason is None and not open_periods:
                reason = "动作不可在任何阶段执行"
            if reason:
                blocked.append({"action_id": a.id, "customer_id": c.id, "reason": reason})
            else:
                pairs.append((a, c))
                periods_of[key] = tuple(open_periods)
    return pairs, blocked, periods_of


# ---------- 用量、违规与瓶颈 ----------


def _used_resources(inp: SolveInput) -> list[str]:
    """报表中展示的资源：四项标准资源。"""
    return list(CAP_LABEL)


def _usage_of(inp: SolveInput, items: list[dict], periods, rid: str, scope: ConstraintIn | None = None) -> float:
    actions = {a.id: a for a in inp.actions}
    total = 0.0
    for it in items:
        if it["period"] not in periods:
            continue
        a = actions[it["action_id"]]
        if scope is not None and not scope.matches(a, it.get("customer_id")):
            continue
        total += consumption_of(a).get(rid, 0)
    if scope is None or scope.is_global:
        total += sum(rv.consumption.get(rid, 0) for rv in inp.reserves if rv.period in periods)
        total += sum(v for (p, r), v in inp.offsets.items() if r == rid and p in periods)
    return total


def compute_usage(inp: SolveInput, items: list[dict]) -> dict[str, Any]:
    """根据方案明细计算各道上限的占用与违规。items 需含 period、action_id。"""
    actions = {a.id: a for a in inp.actions}
    res = resource_map(inp)
    wins = window_map(inp)
    rules = all_constraints(inp)
    global_caps: dict[tuple[str, str], float] = {}
    for r in rules:
        if r.operator == "sum" and r.is_global and r.max is not None:
            k = (r.window, r.resource_id)
            global_caps[k] = min(global_caps.get(k, r.max), r.max)
    shown_windows = ["FIRST", "ALL"] + sorted(
        {w for w, _ in global_caps} - {"FIRST", "ALL"}
    )
    usage: dict[str, dict] = {}
    for wid in shown_windows:
        name, periods = wins[wid]
        lim = inp.limits.get(wid)
        caps = {}
        for rid in _used_resources(inp):
            val = round(_usage_of(inp, items, periods, rid), 2)
            if rid in CAP_LABEL:
                val = int(val) if rid in ("event_cap", "deep_cap") else val
            cap = global_caps.get((wid, rid))
            if rid not in CAP_LABEL and cap is None and val == 0:
                continue
            caps[rid] = {
                "label": CAP_LABEL.get(rid) or (res[rid].name if res[rid].unit in res[rid].name else f"{res[rid].name}（{res[rid].unit}）"),
                "unit": res[rid].unit,
                "used": val,
                "cap": cap,
                "remaining": None if cap is None else round(cap - val, 2),
                "over": cap is not None and val > cap + 1e-9,
            }
        usage[wid] = {"name": lim.name if lim else name, "caps": caps}

    action_counts = []
    for a in inp.actions:
        first = sum(1 for it in items if it["action_id"] == a.id and it["period"] == "FIRST")
        later = sum(1 for it in items if it["action_id"] == a.id and it["period"] == "LATER")
        cap = a.count_cap
        if inp.cap_scope == "PHASE" and a.count_cap is not None:
            over = first > cap or later > cap
        else:
            over = cap is not None and first + later > cap
        action_counts.append(
            {
                "action_id": a.id,
                "name": a.name,
                "segment_id": a.segment_id,
                "category": a.category,
                "first": first,
                "later": later,
                "total": first + later,
                "cap": cap,
                "over": over,
            }
        )

    violations = []
    for wid, u in usage.items():
        for key, c in u["caps"].items():
            if c["over"]:
                violations.append(f"{u['name']}{c['label']}超限：{c['used']} > {c['cap']}")
    for ac in action_counts:
        if ac["over"]:
            violations.append(f"{ac['action_id']} {ac['name']}次数超限：上限 {ac['cap']}")

    report: list[dict] = []  # 自定义限制已下线，保留空列表兼容旧结果
    return {"usage": usage, "action_counts": action_counts, "violations": violations, "constraints": report}


def _binding(usage: dict, inp: SolveInput, report: list[dict] | None = None) -> list[str]:
    """找出已用满或余量不足以再做任何一个动作的上限，即决定结果的瓶颈。"""
    enabled = [a for a in inp.actions if a.enabled]
    if not enabled:
        return []
    smallest: dict[str, float] = {}
    for a in enabled:
        for rid, v in consumption_of(a).items():
            if v > 0:
                smallest[rid] = min(smallest.get(rid, v), v)
    result = []
    for wid, u in usage.items():
        for key, c in u["caps"].items():
            if c["cap"] is None:
                continue
            rem = c["remaining"]
            if rem <= 1e-9 or rem < smallest.get(key, 0) - 1e-9:
                result.append(f"{u['name']}·{c['label']}（{c['used']}/{c['cap']}）")
    for r in report or []:
        if r["operator"] == "count" and r["max"] is not None and r["used"] >= r["max"]:
            result.append(f"{r['name']}（{r['used']}/{int(r['max'])}）")
    return result


# ---------- 求解 ----------


def _solve_stage(model: cp_model.CpModel, inp: SolveInput):
    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = inp.time_limit_seconds
    solver.parameters.num_workers = 1  # 问题规模小，单线程保证结果可复现
    solver.parameters.random_seed = 0
    status = solver.Solve(model)
    return solver, status


def solve(inp: SolveInput) -> dict[str, Any]:
    pairs, blocked, periods_of = _candidates(inp)
    model = cp_model.CpModel()
    y: dict[tuple[str, str, str], cp_model.IntVar] = {}
    for a, c in pairs:
        for p in periods_of[(a.id, c.id)]:
            y[(a.id, c.id, p)] = model.NewBoolVar(f"y_{a.id}_{c.id}_{p}")
        # 同一动作对同一客户 90 天内最多做一次
        model.Add(sum(y[(a.id, c.id, p)] for p in periods_of[(a.id, c.id)]) <= 1)
        if c.excluded and (a.id, c.id, "LATER") in y:
            model.Add(y[(a.id, c.id, "LATER")] == 0)

    actions = {a.id: a for a in inp.actions}
    customers = {c.id: c for c in inp.customers}
    res = resource_map(inp)
    wins = window_map(inp)
    rules = all_constraints(inp)

    # 求和与计数约束（资源上限、单项次数上限）
    for r in rules:
        if r.operator not in ("sum", "count"):
            continue
        periods = wins[r.window][1]
        sel = [(k, v) for k, v in y.items() if k[2] in periods and r.matches(actions[k[0]], k[1])]
        if r.operator == "count":
            expr = sum(v for _, v in sel)
            if r.max is not None:
                model.Add(expr <= int(r.max))
            if r.min is not None:
                model.Add(expr >= int(r.min))
            continue
        rs = res[r.resource_id]
        const = 0
        if r.is_global:
            const += sum(_ticks(rv.consumption.get(rs.id, 0), rs) for rv in inp.reserves if rv.period in periods)
            const += sum(_ticks(val, rs) for (p, rid), val in inp.offsets.items() if rid == rs.id and p in periods)
        expr = sum(_ticks(consumption_of(actions[k[0]]).get(rs.id, 0), rs) * v for k, v in sel) + const
        if r.max is not None:
            model.Add(expr <= _ticks(r.max, rs))
        if r.min is not None:
            model.Add(expr >= _ticks(r.min, rs))

    # 冻结首轮（复盘后只重排后续阶段）
    lock_notes = []
    if inp.fixed_first is not None:
        fixed = set(map(tuple, inp.fixed_first))
        for (aid, cid, p), v in y.items():
            if p == "FIRST":
                model.Add(v == (1 if (aid, cid) in fixed else 0))
        lock_notes.append(f"首轮已执行，冻结 {len(fixed)} 个动作")

    # 资源账：已锁定 / 已发生的分配必须保留
    for aid, cid, p in inp.fixed_items:
        if (aid, cid, p) in y:
            model.Add(y[(aid, cid, p)] == 1)
    if inp.fixed_items:
        lock_notes.append(f"资源账已锁定或已发生 {len(inp.fixed_items)} 项，先行扣除")

    # 人工锁定
    for lk in inp.locks:
        sel = [
            v
            for k, v in y.items()
            if k[0] == lk.action_id
            and (lk.period is None or k[2] == lk.period)
            and (lk.customer_id is None or k[1] == lk.customer_id)
        ]
        where = f"{PERIOD_LABEL.get(lk.period, '90天合计')}"
        target = f"{lk.action_id}" + (f"→{lk.customer_id}" if lk.customer_id else "")
        if lk.mode == "FORBID":
            for v in sel:
                model.Add(v == 0)
            lock_notes.append(f"禁止 {target}（{where}）")
        elif lk.mode == "MAX":
            model.Add(sum(sel) <= lk.max_count)
            lock_notes.append(f"{target} 至多 {lk.max_count} 次（{where}）")
        else:
            if not sel:
                lock_notes.append(f"要求 {target}（{where}）无法满足：没有可投的客户")
                model.Add(0 >= lk.min_count)
            else:
                model.Add(sum(sel) >= lk.min_count)
                lock_notes.append(f"要求 {target} 至少 {lk.min_count} 次（{where}）")

    # 平局规则（保证同样条件得到同样方案）：得分相同 → 花钱少优先 → 客户编号靠前的先排进首轮。
    # 首轮的平局分整体压过后 60 天，避免「首轮换一家、后 60 天换回来」时两边平局分相等、结果随机。
    tie: dict[tuple[str, str, str], int] = {}
    later_keys = sorted((k for k in y if k[2] == "LATER"), key=lambda k: (k[1], k[0]))
    first_keys = sorted((k for k in y if k[2] == "FIRST"), key=lambda k: (k[1], k[0]))
    for i, k in enumerate(later_keys):
        tie[k] = len(later_keys) - i
    step = sum(tie.values()) + 1
    for i, k in enumerate(first_keys):
        tie[k] = (len(first_keys) - i) * step
    tie_weight = sum(tie.values()) + 1  # 平局分合计不会超过一个成本单位

    solver, status, stages = _solve_by_score(model, inp, y, tie, tie_weight)
    status_name = solver.StatusName(status)

    base = {
        "status": status_name,
        "feasible": status in (cp_model.OPTIMAL, cp_model.FEASIBLE),
        "stages": stages,
        "locks": lock_notes,
        "blocked": blocked,
        "params": {"cap_scope": inp.cap_scope},
        "reserves": [
            {"id": rv.id, "name": rv.name, "period": rv.period, "consumption": rv.consumption, "release": rv.release}
            for rv in inp.reserves
        ],
    }
    if not base["feasible"]:
        base.update(
            items=[],
            usage={},
            action_counts=[],
            constraints=[],
            violations=["在当前上限和锁定条件下没有可行方案，请检查锁定项或放宽上限"],
            binding=[],
            segments=[],
            totals={},
        )
        return base

    items = []
    for (aid, cid, p), v in y.items():
        if not solver.Value(v):
            continue
        a = actions[aid]
        c = customers[cid]
        item = {
            "period": p,
            "period_label": PERIOD_LABEL[p],
            "action_id": aid,
            "action_name": a.name,
            "category": a.category,
            "segment_id": a.segment_id,
            "customer_id": cid,
            "customer_label": c.label,
            "unit_cost_wan": a.unit_cost_wan,
            "unit_person_days": a.unit_person_days,
            "consumption": consumption_of(a),
            "customer_score": round(c.score, 3),
            "engagement": c.engagement,
            "purchase": c.purchase,
        }
        pv = inp.pair_values.get((aid, cid)) or PairValue()
        item.update(score=round(pv.score, 3), score_counted=0, basis=pv.basis, pending=pv.pending, value=0)
        items.append(item)
    items.sort(key=lambda it: (PERIODS.index(it["period"]), it["action_id"], it["customer_id"]))
    # 一家客户在一个时段只算一次分：按其中得分最高的动作计分（同分取动作编号靠前的）
    best: dict[tuple[str, str], dict] = {}
    for it in items:
        k = (it["customer_id"], it["period"])
        if it["score"] > 0 and (k not in best or it["score"] > best[k]["score"]):
            best[k] = it
    for it in best.values():
        it["score_counted"] = it["value"] = it["score"]
    usage = compute_usage(inp, items)
    binding = _binding(usage["usage"], inp, usage["constraints"])
    for it in items:
        it["bottlenecks"] = [
            b for b in binding
            if any(CAP_LABEL.get(rid, res[rid].name) in b for rid in it["consumption"])
            or b.startswith(f"{it['action_id']} ")
        ]

    segments = []
    seg_ids = sorted({a.segment_id for a in inp.actions})
    for s in seg_ids:
        for p in PERIODS:
            sel = [it for it in items if it["segment_id"] == s and it["period"] == p]
            segments.append(
                {
                    "segment_id": s,
                    "segment_name": inp.segment_names.get(s, s),
                    "period": p,
                    "count": len(sel),
                    "cost_wan": round(sum(it["unit_cost_wan"] for it in sel), 2),
                    "person_days": round(sum(it["unit_person_days"] for it in sel), 2),
                    "value": round(sum(it["value"] for it in sel), 3),
                    "customers": sorted({it["customer_id"] for it in sel}),
                }
            )
    first = [it for it in items if it["period"] == "FIRST"]
    later = [it for it in items if it["period"] == "LATER"]
    totals = {
        "first_score": round(sum(it["score_counted"] for it in first), 3),
        "later_score": round(sum(it["score_counted"] for it in later), 3),
        "first_cost_wan": round(sum(it["unit_cost_wan"] for it in first), 2),
        "total_cost_wan": round(sum(it["unit_cost_wan"] for it in items), 2),
    }
    base.update(
        items=items,
        binding=binding,
        segments=segments,
        totals=totals,
        **usage,
    )
    return base


def _solve_by_score(model, inp: SolveInput, y, tie, tie_weight):
    """逐级求解：① 首轮客户得分 ② 后 60 天客户得分 ③ 花钱最少 + 平局规则。

    一家客户在一个时段只算一次分：每个（客户, 时段）至多一个计分变量为 1，取到的是其中得分最高的动作。
    """
    actions = {a.id: a for a in inp.actions}
    counted: dict[tuple[str, str, str], cp_model.IntVar] = {}
    groups: dict[tuple[str, str], list] = {}
    for k, v in y.items():
        aid, cid, p = k
        z = model.NewBoolVar(f"z_{aid}_{cid}_{p}")
        model.Add(z <= v)
        counted[k] = z
        groups.setdefault((cid, p), []).append(z)
    for zs in groups.values():
        model.Add(sum(zs) <= 1)

    def score(k):
        pv = inp.pair_values.get((k[0], k[1])) or PairValue()
        return int(round(pv.score * VALUE_SCALE))

    first = sum(score(k) * z for k, z in counted.items() if k[2] == "FIRST")
    later = sum(score(k) * z for k, z in counted.items() if k[2] == "LATER")
    cost = sum(_i(actions[k[0]].unit_cost_wan) * v for k, v in y.items())
    tie_expr = sum(tie[k] * v for k, v in y.items())

    stages = []
    solver = status = None
    for name, expr in (("首轮客户得分", first), ("后60天客户得分", later)):
        model.Maximize(expr)
        solver, status = _solve_stage(model, inp)
        if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
            return solver, status, stages
        best = int(round(solver.ObjectiveValue()))
        stages.append({"name": name, "value": round(best / VALUE_SCALE, 3), "status": solver.StatusName(status),
                       "gap": _gap(solver)})
        model.Add(expr >= best)
    # 最后：花钱最少，再按平局规则
    model.Maximize(-cost * tie_weight + tie_expr)
    solver, status = _solve_stage(model, inp)
    if status in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        stages.append({"name": "花费（万元）", "value": round(solver.Value(cost) / SCALE, 2),
                       "status": solver.StatusName(status), "gap": _gap(solver)})
    return solver, status, stages


def _gap(solver) -> float:
    obj, bound = solver.ObjectiveValue(), solver.BestObjectiveBound()
    return round(abs(bound - obj) / max(1.0, abs(obj)), 4)


# ---------- 对比 ----------


def resource_delta(a: dict, b: dict, window: str = "FIRST") -> list[dict]:
    ca = (a.get("usage") or {}).get(window, {}).get("caps", {})
    cb = (b.get("usage") or {}).get(window, {}).get("caps", {})
    out = []
    for rid in list(dict.fromkeys([*ca, *cb])):
        x, z = ca.get(rid, {}), cb.get(rid, {})
        av, bv = x.get("used", 0), z.get("used", 0)
        out.append({"resource_id": rid, "label": (x or z).get("label", rid), "a": av, "b": bv,
                    "delta": round(bv - av, 2)})
    return out


def compare(a: dict, b: dict) -> dict:
    """对比两个求解结果：动作增减、客群投向变化、首轮客户得分与资源差。"""

    def key(it):
        return (it["period"], it["action_id"], it["customer_id"])

    ka = {key(it): it for it in a.get("items", [])}
    kb = {key(it): it for it in b.get("items", [])}
    removed = [ka[k] for k in sorted(ka.keys() - kb.keys())]
    added = [kb[k] for k in sorted(kb.keys() - ka.keys())]
    seg = []
    sa = {(s["segment_id"], s["period"]): s for s in a.get("segments", [])}
    sb = {(s["segment_id"], s["period"]): s for s in b.get("segments", [])}
    for k in sorted(sa.keys() | sb.keys()):
        x, z = sa.get(k), sb.get(k)
        seg.append(
            {
                "segment_id": k[0],
                "segment_name": (x or z)["segment_name"],
                "period": k[1],
                "a_count": x["count"] if x else 0,
                "b_count": z["count"] if z else 0,
                "a_cost": x["cost_wan"] if x else 0,
                "b_cost": z["cost_wan"] if z else 0,
            }
        )
    ta, tb = a.get("totals", {}), b.get("totals", {})
    out = {
        "removed": removed,
        "added": added,
        "segments": seg,
        "a_totals": ta,
        "b_totals": tb,
        "a_binding": a.get("binding", []),
        "b_binding": b.get("binding", []),
        "resource_delta": resource_delta(a, b, "FIRST"),
    }
    if "first_score" in ta and "first_score" in tb:
        out["score_delta"] = round(tb["first_score"] - ta["first_score"], 3)
    elif "first_adv" in ta and "first_adv" in tb:  # 改用客户得分前批准的旧版本：照原样按推进分比
        out["adv_delta"] = round(tb["first_adv"] - ta["first_adv"], 3)
    return out
