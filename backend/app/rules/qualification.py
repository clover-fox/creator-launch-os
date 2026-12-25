"""客户分级规则（docs/customer-qualification-rules.md 定稿）：纯计算，不依赖数据库。

流程：两次独立抽取 → 逐条校验（引文、主体、时态、要素、来源等级）→ 双抽合并 → 有效期 →
冲突裁决（权限和范围优先，再比时间）→ 组织继承 → 客户状态（8 个维度，0 为未知）→
动作关卡（预留 / 锁定）→ 主行动 + 并行核实任务 → 展示阶段 → 排序分。

保守原则：往 0 收、不花钱、不放弃。所有阈值、词表、关卡、问法都来自配置。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

# ---------- 配置 ----------


class Rec(BaseModel):
    model_config = ConfigDict(extra="forbid")


class DimensionCfg(Rec):
    id: str = Field(pattern=r"^[A-Z][A-Za-z0-9_]*$")
    name: str
    kind: Literal["positive", "risk"] = "positive"
    max: int = Field(3, ge=1, le=9)
    min: int = Field(-1, ge=-9, le=-1)
    scope: Literal["customer", "action", "project_period"] = "customer"
    levels: dict[str, str]
    validity: dict[str, Any] = Field(default_factory=lambda: {"default": 30})
    dual_levels: list[int] = Field(default_factory=list)
    fields: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def check(self):
        if self.kind == "positive" and self.min != -1:
            raise ValueError(f"{self.id}：正向维度负数只设 -1 一级")
        if "0" not in self.levels:
            raise ValueError(f"{self.id}：缺少 0（未知）的中文名")
        return self

    def label(self, v: int) -> str:
        return self.levels.get(str(v), str(v))


class ActionGate(Rec):
    name: str
    short: str = ""
    reserve: list[Any] = Field(default_factory=list)
    lock: list[Any] = Field(default_factory=list)
    prepare: list[Any] = Field(default_factory=list)
    follow: list[str] = Field(default_factory=list)
    verify_action: bool = False


# 资源种类由代码定（与资源上限表四列对应），规则文件只填用量，不新增资源
RESOURCE_UNITS = {"budget_wan": "万元", "person_days_cap": "人天", "event_cap": "场", "deep_cap": "次"}
Period = Literal["FIRST", "LATER"]


def _check_resources(owner: str, amounts: dict[str, float]) -> None:
    unknown = set(amounts) - set(RESOURCE_UNITS)
    if unknown:
        raise ValueError(f"{owner} 只能填 {'、'.join(RESOURCE_UNITS)}，不认识 {sorted(unknown)}")


class VerifyReserve(Rec):
    """首轮核实预留（题目没给，是我们补的假设）：不挂在动作上的固定占用。"""

    id: str = "verify_reserve"
    name: str = "首轮核实预留"
    period: Period = "FIRST"
    consumption: dict[str, float] = Field(default_factory=dict)
    release: str = ""

    @model_validator(mode="after")
    def check(self):
        _check_resources("首轮核实预留", self.consumption)
        return self


class Commitments(Rec):
    """解约规则（题目没给，是我们补的假设）：谁可解除锁定、哪些时段能撤、解约费。"""

    unlock_approvers: list[str] = Field(default_factory=list)
    unlock_periods: list[Period] = Field(default_factory=lambda: ["FIRST", "LATER"])
    cancellation: dict[str, float] = Field(default_factory=dict)

    @model_validator(mode="after")
    def check(self):
        _check_resources("解约费", self.cancellation)
        return self


class QualConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: str = ""
    settings: dict[str, Any] = Field(default_factory=dict)
    dimensions: list[DimensionCfg]
    validation: dict[str, Any] = Field(default_factory=dict)
    m_actions: dict[str, dict[str, Any]] = Field(default_factory=dict)
    facts: dict[str, dict[str, Any]] = Field(default_factory=dict)
    organizations: list[dict[str, Any]] = Field(default_factory=list)
    lock_common: list[Any] = Field(default_factory=list)
    actions: dict[str, ActionGate] = Field(default_factory=dict)
    paths: dict[str, list[str]] = Field(default_factory=dict)
    stages: list[dict[str, Any]] = Field(default_factory=list)
    decision_order: list[str] = Field(default_factory=list)
    no_response: dict[str, Any] = Field(default_factory=dict)
    teams: dict[str, str] = Field(default_factory=dict)
    ask_roles: dict[str, dict[str, str]] = Field(default_factory=dict)
    pending_vocab: dict[str, list[str]] = Field(default_factory=dict)
    low_priority_pending: list[str] = Field(default_factory=list)
    scope_doubt_keywords: list[str] = Field(default_factory=list)
    keep_star_with_sales: list[str] = Field(default_factory=list)
    questions: dict[str, Any] = Field(default_factory=dict)
    cohorts: dict[str, dict[str, Any]] = Field(default_factory=dict)
    allocation: dict[str, Any] = Field(default_factory=dict)
    verify_reserve: VerifyReserve | None = None
    commitments: Commitments = Field(default_factory=Commitments)
    customer_names: dict[str, str] = Field(default_factory=dict)
    analysis: dict[str, Any] = Field(default_factory=dict)  # 方案分析：动作分两步、促成成交的条件

    @model_validator(mode="after")
    def check_refs(self):
        ids = [d.id for d in self.dimensions]
        if len(ids) != len(set(ids)):
            raise ValueError("维度 ID 重复")
        for aid, gate in self.actions.items():
            for part in ("reserve", "lock", "prepare"):
                for cond in getattr(gate, part):
                    for c in _flatten(cond):
                        parse_cond(c, set(ids), set(self.facts))
            for f in gate.follow:
                if f not in self.actions:
                    raise ValueError(f"{aid} 的后续动作 {f} 未配置关卡")
        for c in self.lock_common:
            for x in _flatten(c):
                parse_cond(x, set(ids), set(self.facts))
        for name, cid in self.customer_names.items():
            if not name or not re.fullmatch(r"C\d{2,}", str(cid)):
                raise ValueError(f"客户名称 {name} 必须对应客户编号（如 C16）")
        return self

    # 便捷访问
    @property
    def dims(self) -> dict[str, DimensionCfg]:
        return {d.id: d for d in self.dimensions}

    def setting(self, key: str, default=None):
        return self.settings.get(key, default)

    def customer_id_of(self, name: str) -> str:
        """门店名换成客户编号；本来就是编号或不认识的名称原样返回。"""
        return self.customer_names.get(str(name).strip(), str(name).strip())

    def customer_ids_in(self, text: str) -> list[str]:
        """原文提到的客户编号：直接写的编号，加上按 customer_names 识别出的门店名。原文本身不改。"""
        ids = CUSTOMER_ID.findall(text or "")
        return ids + [cid for name, cid in self.customer_names.items() if name in (text or "") and cid not in ids]

    def scope_label(self, dim: str, key: str) -> str:
        if not key:
            return ""
        if key in self.actions:
            return f"{key} {self.actions[key].short or self.actions[key].name}"
        if key in self.m_actions:
            return key
        if dim == "B":
            return " / ".join(part for part in key.split("|") if part)
        return "行动范围待核实"


def _flatten(cond) -> list[str]:
    if isinstance(cond, dict):
        return [cond["if"], *cond.get("then", [])]
    return [cond]


_COND = re.compile(r"^(?:(fact|done|chain_done|org):)?([A-Za-z_]\w*)(?:\[(\w+)\])?\s*(?:(>=|<=|==|!=|>|<)\s*(-?\d+))?$")
# org:角色 —— 按 organizations 里的总部—门店关系判断客户的组织角色，决定动作适用于谁
ORG_ROLES = {"hq": "总部", "store": "门店"}


@dataclass(frozen=True)
class Cond:
    raw: str
    kind: str  # dim / fact / done / chain_done / org
    name: str
    action: str | None = None
    op: str | None = None
    value: int | None = None


def parse_cond(text: str, dims: set[str], facts: set[str]) -> Cond:
    m = _COND.match(str(text).strip())
    if not m:
        raise ValueError(f"无法解析的关卡条件：{text}")
    prefix, name, act, op, val = m.groups()
    kind = prefix or "dim"
    if kind == "dim" and name not in dims:
        raise ValueError(f"关卡条件 {text} 引用未知维度 {name}")
    if kind == "fact" and name not in facts:
        raise ValueError(f"关卡条件 {text} 引用未登记的事实 {name}")
    if kind in ("dim", "fact") and op is None:
        raise ValueError(f"关卡条件 {text} 缺少比较")
    if kind == "org" and (name not in ORG_ROLES or op is not None or act is not None):
        raise ValueError(f"关卡条件 {text} 的组织角色只能写 {'、'.join('org:' + r for r in ORG_ROLES)}")
    return Cond(str(text), kind, name, act, op, int(val) if val is not None else None)


def _cmp(a: int, op: str, b: int) -> bool:
    return {">=": a >= b, "<=": a <= b, "==": a == b, "!=": a != b, ">": a > b, "<": a < b}[op]


class UniqueKeyLoader(yaml.SafeLoader):
    """同一层重复的键直接报错，避免后写的悄悄覆盖前写的。"""

    def construct_mapping(self, node, deep=False):
        self.flatten_mapping(node)
        result = {}
        for key_node, value_node in node.value:
            key = self.construct_object(key_node, deep=deep)
            if key in result:
                raise ValueError(f"第 {key_node.start_mark.line + 1} 行重复字段 {key}")
            result[key] = self.construct_object(value_node, deep=deep)
        return result


def load_config(text: str) -> QualConfig:
    data = yaml.load(text, Loader=UniqueKeyLoader)
    return QualConfig.model_validate(data)


# ---------- 抽取与校验 ----------


@dataclass
class Note:
    id: str
    customer_id: str
    source: str
    date: date
    text: str
    channel: str = "oral"  # oral / written
    trusted_structured: bool = False
    reported: bool = False  # 整份材料是转述（如销售周报）
    segment_id: str = ""


@dataclass
class Claim:
    dim: str = ""
    value: int = 0
    quote: str = ""
    speaker: str = ""
    role: str = ""
    fact_date: date | None = None
    action: str | None = None
    project: str | None = None
    period: str | None = None
    polarity: str = "affirm"
    tense: str = ""
    elements: dict = field(default_factory=dict)
    tags: dict = field(default_factory=dict)
    reported: bool = False
    structured: bool = False
    covers: list = field(default_factory=list)
    corrects: bool = False
    subject: str | None = None
    kind: str = "dim"  # dim / fact / defer
    name: str = ""  # fact 名
    until: date | None = None  # defer

    @classmethod
    def from_dict(cls, d: dict) -> "Claim":
        d = dict(d)
        for k in ("fact_date", "until"):
            if d.get(k) and isinstance(d[k], str):
                d[k] = date.fromisoformat(d[k])
        known = set(cls.__dataclass_fields__)
        return cls(**{k: v for k, v in d.items() if k in known})


@dataclass
class Judged:
    """一条证据经校验、双抽合并后的结果。"""

    note_id: str
    customer_id: str
    dim: str
    key: str  # 维度内的范围：M 为动作，B 为“项目|周期”，其余为空
    value: int
    runs: list
    checks: list[str]
    grade: str  # 一手书面 / 一手口头 / 二手
    fact_date: date
    valid_until: date | None
    authority: int
    quote: str = ""
    speaker: str = ""
    role: str = ""
    polarity: str = "affirm"
    missing: list[str] = field(default_factory=list)
    tags: dict = field(default_factory=dict)
    action: str | None = None  # M 的动作说法
    catalog_action: str | None = None  # 映射到本客群目录动作
    covers: list = field(default_factory=list)
    corrects: bool = False
    kind: str = "dim"
    until: date | None = None
    origin: str = "extract"
    agreed_date: date | None = None
    row_id: int | None = None  # 台账中的证据编号（来自数据库时）


SEPARATOR_NORM = re.compile(r"[\s，,。：:、“”\"'（）()！!？?]")


def norm_text(s: str) -> str:
    return SEPARATOR_NORM.sub("", s or "")


# 日期与客户编号的写法：校验（parse_dates、主体校验）共用这一份
DATE_PATTERNS = [
    re.compile(r"(\d{4})[-/.年](\d{1,2})[-/.月](\d{1,2})日?"),
    re.compile(r"(?<!\d)(\d{1,2})月(\d{1,2})[日号]"),
    re.compile(r"(?<![\d/-])(\d{1,2})[-/](\d{1,2})(?![\d/-])"),
]
CUSTOMER_ID = re.compile(r"(?<![A-Za-z0-9])C\d{2,}(?!\d)")


def parse_dates(text: str, year: int) -> set[date]:
    """解析文本中的确定日期；“下周三”“月底”之类不能唯一解析，返回空。"""
    if isinstance(text, date):
        return {text}
    out: set[date] = set()
    s = str(text or "")
    for m in DATE_PATTERNS[0].finditer(s):
        try:
            out.add(date(int(m.group(1)), int(m.group(2)), int(m.group(3))))
        except ValueError:
            pass
        s = s.replace(m.group(0), " ")
    for pat in DATE_PATTERNS[1:]:
        for m in pat.finditer(s):
            try:
                out.add(date(year, int(m.group(1)), int(m.group(2))))
            except ValueError:
                pass
    return out


def unique_date(text, year: int) -> date | None:
    ds = parse_dates(text, year)
    return next(iter(ds)) if len(ds) == 1 else None


GRADE_ORDER = {"二手": 0, "一手口头": 1, "一手书面": 2}
ELEMENT_LABELS = {
    "accept": "客户明确同意",
    "action": "具体行动",
    "approver": "审批人",
    "authority": "说话人权限",
    "authority_confirm": "确认审批权限",
    "competitor_status": "竞品状态",
    "contact": "对接人",
    "date": "约定日期",
    "dept": "采购归口部门",
    "dept_or_approver": "采购归口部门或审批人",
    "document_scope": "文件覆盖范围",
    "done": "已完成",
    "duration": "时长",
    "end_date": "限制结束日期",
    "escalation": "上报路径",
    "fact_date": "事实日期",
    "no_competitor": "没有竞品",
    "nodes": "采购流程节点",
    "nonexclusive": "无排他",
    "period": "预算周期",
    "person": "人员安排",
    "project": "采购项目",
    "restricted_action": "受限行动",
    "restriction": "限制条件",
    "role_or_referral": "职务或引荐",
    "scene": "具体使用场景",
    "self_responsible": "确认由本人负责",
    "specific_action": "授权行动",
    "usage_match": "符合注册证用途",
    "venue": "场地",
}
TENSE_LABELS = {"past": "已发生", "planned": "计划中"}


def element_label(key: str) -> str:
    return ELEMENT_LABELS.get(key, "未登记要素")


def display_check(check: str) -> str:
    """兼容已有台账中的校验文字，保留引文原样。"""
    prefix = r"^(第 \d+ 次抽取：)?"
    check = re.sub(
        prefix + r"缺要素 ([a-z_]+(?:、[a-z_]+)*)(?=，)",
        lambda m: f"{m[1] or ''}缺要素 {'、'.join(map(element_label, m[2].split('、')))}",
        check,
    )
    return re.sub(
        prefix + r"时态不符（([a-z_]*)）",
        lambda m: f"{m[1] or ''}时态不符（{TENSE_LABELS.get(m[2], '未注明')}）",
        check,
    )


class Engine:
    """绑定一份配置的规则引擎。"""

    def __init__(self, cfg: QualConfig, catalog: dict[str, dict] | None = None):
        self.cfg = cfg
        self.dims = cfg.dims
        self.val = cfg.validation
        self.roles: dict[str, dict] = self.val.get("role_vocab", {})
        self.catalog = catalog or {}  # 动作 → {segment_id, cap, unit_cost, enabled}；适用对象由关卡的 org: 条件判断
        self.orgs = {o["id"]: o for o in cfg.organizations}
        self.member_of = {m: o["id"] for o in cfg.organizations for m in o.get("members", [])}

    # ----- 词表 -----

    def role_info(self, role: str) -> dict | None:
        return self.roles.get(role.strip()) if role else None

    def map_action(self, label: str | None, segment: str) -> str | None:
        if not label:
            return None
        if label in self.cfg.actions:
            return label
        spec = self.cfg.m_actions.get(label, {})
        return (spec.get("catalog") or {}).get(segment)

    def m_spec(self, label: str | None) -> dict:
        return self.cfg.m_actions.get(label or "", {})

    # ----- 单条校验 -----

    def source_channel(self, source: str) -> tuple[str, bool]:
        """客户明细的证据来源 → (oral / written, 是否转述)。对照表在 rules.yaml validation.source_channels；不认识的来源按转述算。"""
        table = self.val.get("source_channels") or {}
        name = (source or "").strip()
        if name in table.get("reported", []):
            return "written", True
        if name in table.get("oral", []):
            return "oral", False
        if name in table.get("written", []):
            return "written", False
        return "written", True

    def grade_of(self, note: Note, cl: Claim) -> str:
        """来源等级只按证据来源判：转述（来源是转述、抽取标了转述或引文带转述词）→ 二手；否则一手（书面 / 口头）。
        和说话人无关：原文没写是谁说的，说话人留空，一手、转述照旧按来源判。"""
        if note.reported or cl.reported or any(
            word in cl.quote for word in self.val.get("reported_terms", [])
        ):
            return "二手"
        return "一手书面" if note.channel == "written" else "一手口头"

    def _element_ok(self, el: str, cl: Claim, year: int) -> bool:
        e = cl.elements or {}
        if el == "role_or_referral":
            return bool((self.role_info(cl.role) and cl.role in cl.quote) or
                        e.get("referral") and any(word in cl.quote for word in ("联系人", "引荐")))
        if el == "dept_or_approver":
            return any(isinstance(e.get(k), str) and e[k] in cl.quote for k in ("dept", "approver"))
        if el in ("date", "end_date"):
            parsed = unique_date(e.get(el) or cl.tags.get(el), year)
            return parsed is not None and parse_dates(cl.quote, year) == {parsed}
        if el == "usage_match":
            return self.usage_match(e.get("scene"))
        if el == "done":
            completed = self.val.get("completed_terms", [])
            if cl.tense:
                return cl.tense == "past" and any(term in cl.quote for term in completed)
            # 漏填时态时，只认同一动作紧贴明确完成词的陈述，不能借用上一动作的完成词。
            if re.search(r"如果|假如|若|是否|能否|尚未|没|未|不|待确认|预计|计划|[?？吗]", cl.quote):
                return False
            terms = self.m_spec(cl.action).get("quote_terms", [cl.action])
            return any(action and action + term in cl.quote for action in terms for term in completed)
        if el == "action":
            return bool(cl.action)
        terms = self.val.get("affirmation_vocab", {}).get(el)
        if terms:
            # 引文里任何一个肯定词前面紧跟否定（不同意、没确认、未接受）就不算：拿不准就判低
            if any(neg + term in cl.quote for term in terms for neg in ("不", "没", "未")):
                return False
            return bool(e.get(el)) and any(term in cl.quote for term in terms)
        if el in ("project", "period"):
            value = e.get(el) or getattr(cl, el, None)
            return isinstance(value, str) and bool(value) and value in cl.quote
        if el in ("competitor_status", "end_date", "restricted_action"):
            value = e.get(el) or (cl.tags or {}).get(el)
            action = self.cfg.actions.get(value) if isinstance(value, str) else None
            term = action.short if action and action.short else value
            return isinstance(term, str) and bool(term and term in cl.quote)
        value = e.get(el)
        if isinstance(value, str):
            return bool(value and value in cl.quote)
        return False

    def usage_match(self, scene) -> bool:
        if not scene:
            return False
        for rule in self.val.get("usage_rules") or []:
            if all(rule.get(key) and any(term in str(scene) for term in rule[key])
                   for key in ("scenes", "objects", "limits")):
                return True
        return False

    def elements_for(self, dim: str, level: int) -> list[str]:
        return list(((self.val.get("elements") or {}).get(dim) or {}).get(str(level), []))

    def validate(self, note: Note, cl: Claim) -> tuple[int, list[str], list[str], str]:
        """返回（校验后取值，校验记录，缺失要素，来源等级）。"""
        dim = self.dims[cl.dim]
        v = int(cl.value)
        checks: list[str] = []
        missing: list[str] = []
        year = note.date.year
        if v > dim.max or v < dim.min:
            nv = max(dim.min, min(dim.max, v))
            checks.append(f"{cl.dim}{v} 超出取值范围，按 {nv} 计")
            v = nv
        grade = self.grade_of(note, cl)
        if v == 0:
            return 0, checks, missing, grade
        if cl.fact_date and (cl.fact_date > note.date or cl.fact_date != note.date and
                             cl.fact_date not in parse_dates(cl.quote, year)):
            return 0, checks + ["事实日期无法从原文确认，记 0"], ["fact_date"], grade
        subjects = set(self.cfg.customer_ids_in(cl.quote))
        if cl.dim == "A" and cl.subject == note.customer_id:
            subjects -= set(cl.covers)
        if (cl.subject and cl.subject != note.customer_id) or subjects - {note.customer_id}:
            return 0, checks + [f"主体不符：原文说的是 {cl.subject}，记 0"], missing, grade
        if not cl.quote:
            return 0, checks + ["没有原文引用，记 0"], missing, grade
        seps = self.val.get("quote_separators", [])
        if any(s in cl.quote for s in seps) or cl.quote.strip() not in note.text:
            return 0, checks + [f"引文「{cl.quote}」不是原文中同一主体的连续句子，记 0"], missing, grade
        blocks = re.split(r"(?m)^\s*(C\d{2,})\s*[：:]", note.text)
        if len(blocks) > 1 and not any(subject == note.customer_id and cl.quote.strip() in body
                                       for subject, body in zip(blocks[1::2], blocks[2::2])):
            return 0, checks + ["引文不在该客户对应的纪要段落内，记 0"], missing, grade
        want = (self.val.get("tense") or {}).get(f"{cl.dim}:{v}")
        if want and (cl.tense and cl.tense != want or re.search(r"尚未|未完成|拟开展", cl.quote) and want == "past"):
            checks.append(f"时态不符（{TENSE_LABELS.get(cl.tense, '未注明')}），{cl.dim}{v} 不成立")
            v = v - 1 if v > 0 else 0
        if cl.dim == "M" and v > 0:
            terms = self.m_spec(cl.action).get("quote_terms", [cl.action] if cl.action else [])
            if not any(term in cl.quote for term in terms):
                return 0, checks + ["引文不支持该动作，记 0"], ["action"], grade
            if v < 3 and (not any(word in cl.quote for word in self.val.get("intent_terms", []))
                          or any(word in cl.quote for word in self.val.get("negation_vocab", {}).get("M", []))):
                return 0, checks + ["引文未证实客户意向，记 0"], ["accept"], grade
        if dim.kind == "positive" and v < 0:
            words = (self.val.get("negation_vocab") or {}).get(cl.dim, [])
            if cl.polarity != "negate" or not any(w in cl.quote for w in words):
                return 0, checks + [f"「{cl.quote}」对不上否定词表，不记 -1，记 0"], missing, grade
        elif v > 0:
            if dim.kind == "positive" and cl.polarity != "affirm":
                return 0, checks + ["肯否方向与等级不符，记 0"], missing, grade
            orig = v
            while v > 0:
                need = self.elements_for(cl.dim, v)
                lack = [el for el in need if not self._element_ok(el, cl, year)]
                if not lack:
                    break
                if v == orig:
                    missing = lack
                v -= 1
            if v < orig:
                checks.append(f"缺要素 {'、'.join(map(element_label, missing))}，{cl.dim}{orig} 降为 {v}")
        elif dim.kind == "risk" and v < -1:
            orig = v
            while v < -1:
                lack = [el for el in self.elements_for(cl.dim, v) if not self._element_ok(el, cl, year)]
                if not lack:
                    break
                missing = missing or lack
                v += 1
            if v != orig:
                checks.append(f"缺要素 {'、'.join(map(element_label, missing))}，{cl.dim}{orig} 降为 {v}")
        min_authority = self.val.get("minimum_authority", {}).get(f"{cl.dim}:{v}", 0)
        if (self.role_info(cl.role) or {}).get("authority", 0) < min_authority:
            return 0, checks + ["说话人权限不足，记 0"], ["authority"], grade
        if grade == "二手":
            fho = self.val.get("first_hand_only", {})
            if v in fho.get(dim.kind, []):
                checks.append(f"{cl.dim}{v} 必须来自一手，二手来源记 0")
                v = 0
            cap = int(self.val.get("second_hand_abs_cap", 1))
            if abs(v) > cap:
                nv = cap if v > 0 else -cap
                checks.append(f"二手来源绝对值最多为 {cap}，{cl.dim}{v} 降为 {nv}")
                v = nv
        return v, checks, missing, grade

    # ----- 双抽合并 -----

    def combine(self, dim: str, vals: list[int | None]) -> tuple[int, str]:
        """两次方向一致取绝对值小的，相反取 0；只有一次时锁定级降到非锁定级。"""
        present = [v for v in vals if v is not None]
        dual = set(self.dims[dim].dual_levels)
        if len(present) >= 2:
            a, b = present[0], present[1]
            if a == b:
                return a, ""
            if a == 0 or b == 0 or (a > 0) != (b > 0):
                return 0, f"两次抽取方向不一致（{a} / {b}），取 0"
            v = a if abs(a) < abs(b) else b
            return v, f"两次抽取 {a} / {b}，取绝对值小的 {v}"
        if not present:
            return 0, ""
        v = present[0]
        if v in dual:
            nv = v
            while nv in dual and nv != 0:
                nv = nv - 1 if nv > 0 else nv + 1
            return nv, f"{dim}{v} 是锁定级，只有一次抽取，降为 {nv}"
        return v, ""

    def claim_key(self, cl: Claim, segment: str) -> str:
        dim = self.dims.get(cl.dim)
        if cl.kind == "fact":
            return f"fact:{cl.name}"
        if cl.kind == "defer":
            return "defer"
        if cl.dim == "C" and cl.value <= -3:
            restricted = cl.tags.get("restricted_action") or cl.elements.get("restricted_action")
            return self.map_action(restricted, segment) or restricted or ""
        if dim and dim.scope == "action":
            return self.map_action(cl.action, segment) or (cl.action or "")
        if dim and dim.scope == "project_period":
            e = cl.elements or {}
            return f"{cl.project or e.get('project') or ''}|{cl.period or e.get('period') or ''}"
        return ""

    def valid_until(self, dim: str, v: int, base: date, cl: Claim) -> tuple[date | None, date | None]:
        """返回（有效期截止日，约定日）。"""
        rule = self.dims[dim].validity
        spec = rule.get(str(v), rule.get("default", 30))
        agreed = None
        if dim == "M" and v == 2:
            agreed = unique_date((cl.elements or {}).get("date"), base.year)
        until_field = rule.get("until_field")
        if until_field:
            raw = (cl.tags or {}).get(until_field) or (cl.elements or {}).get(until_field)
            d = unique_date(raw, base.year) if raw else None
            if d:
                return d, agreed
        if spec == "none" or spec is None:
            return None, agreed
        if spec == "agreed_date":
            return agreed, agreed
        return base + timedelta(days=int(spec)), agreed

    @staticmethod
    def clean_claim(note: Note, cl: Claim) -> Claim:
        """抽取结果里原文没写的说话人、职务、预算项目和周期一律清空，不入库。
        说话人、职务要在纪要原文里出现过；预算采购（B）的项目、周期要在引文里出现过（与 B 的要素校验一致）。"""
        text = norm_text(note.text)
        quote = norm_text(cl.quote)
        changes = {}
        for k in ("speaker", "role"):
            v = getattr(cl, k)
            if v and norm_text(v) not in text:
                changes[k] = ""
        elements = dict(cl.elements or {})
        for k in ("project", "period"):
            v = getattr(cl, k)
            if v is not None and not (isinstance(v, str) and v and norm_text(v) in quote):
                changes[k] = None
            ev = elements.get(k)
            if k in elements and not (isinstance(ev, str) and ev and norm_text(ev) in quote):
                elements.pop(k)
        if elements != (cl.elements or {}):
            changes["elements"] = elements
        return replace(cl, **changes) if changes else cl

    def judge_note(self, note: Note, runs: list[list[Claim]], *, manual: bool = False) -> list[Judged]:
        """逐条校验，AI 双抽合并。人工判定由调用方指定，不能由模型输出声明。"""
        if manual and (len(runs) != 1 or any(cl.kind != "dim" for cl in runs[0])):
            raise ValueError("人工抽取只接受一组维度判定")
        by_key: dict[tuple[str, str], list] = {}
        order: list[tuple[str, str]] = []
        runs = [[self.clean_claim(note, cl) for cl in run] for run in runs]
        for ri, run in enumerate(runs[:2]):
            for cl in run:
                if cl.kind == "dim" and cl.dim not in self.dims:
                    continue
                k = (cl.kind if cl.kind != "dim" else cl.dim, self.claim_key(cl, note.segment_id))
                if k not in by_key:
                    by_key[k] = [None, None]
                    order.append(k)
                if by_key[k][ri] is None:
                    by_key[k][ri] = cl
        out: list[Judged] = []
        for k in order:
            pair = by_key[k]
            first = next(c for c in pair if c is not None)
            if first.kind in ("fact", "defer"):
                out.append(self._judge_side(note, k, pair, first))
                continue
            vals, checks, missing, grade = [], [], [], self.grade_of(note, first)
            for ri, cl in enumerate(pair):
                if cl is None:
                    vals.append(None)
                    continue
                v, ch, miss, grade = self.validate(note, cl)
                vals.append(v)
                checks += ch if manual else [f"第 {ri + 1} 次抽取：{c}" for c in ch]
                missing = missing or miss
            if manual:
                v, note_c = vals[0], "人工抽取，按原文和来源校验"
            elif first.structured and note.trusted_structured:
                v, note_c = (vals[0] if vals[0] is not None else 0), "结构化权威证据，免双抽"
            else:
                v, note_c = self.combine(first.dim, vals)
            if note_c:
                checks.append(note_c)
            if v == 2 and first.dim == "M" and all(pair):
                dates = {unique_date(c.elements.get("date"), note.date.year) for c in pair}
                if len(dates) != 1:
                    v = 1
                    checks.append("两次抽取的约定日不一致，M 降为 1")
            if v >= 2 and first.dim == "A" and all(pair):
                scope = {(str(c.elements.get("specific_action")), str(c.elements.get("document_scope"))) for c in pair}
                if len(scope) != 1:
                    v = 1
                    checks.append("两次抽取的授权范围不一致，A 降为 1")
            base = first.fact_date or note.date
            vu, agreed = self.valid_until(first.dim, v, base, first)
            info = self.role_info(first.role) or {}
            covers = set(first.covers).intersection(self.cfg.customer_ids_in(first.quote))
            if not manual:
                covers.intersection_update(pair[1].covers if all(pair) else [])
            out.append(Judged(
                note_id=note.id, customer_id=note.customer_id, dim=first.dim, key=k[1], value=v,
                runs=[] if manual else [None if c is None else c.value for c in pair],
                origin="manual" if manual else "extract", checks=checks,
                grade=min((self.grade_of(note, c) for c in pair if c is not None), key=GRADE_ORDER.get),
                fact_date=base, valid_until=vu, authority=min(
                    int((self.role_info(c.role) or {}).get("authority", self.val.get("authority_default", 0)))
                    for c in pair if c is not None
                ),
                quote=first.quote, speaker=first.speaker, role=first.role, polarity=first.polarity,
                missing=missing, tags=self._tags(first, info), action=first.action,
                catalog_action=self.map_action(first.action, note.segment_id) if first.dim == "M" else None,
                covers=sorted(covers),
                corrects=first.corrects and any(term in first.quote for term in self.val.get("correction_terms", [])),
                agreed_date=agreed,
            ))
        return out

    def _tags(self, cl: Claim, info: dict) -> dict:
        tags = dict(cl.tags or {})
        if cl.dim == "K" and info.get("level"):
            tags.setdefault("role_level", info["level"])
        if cl.dim == "K" and (cl.elements or {}).get("referral"):
            tags["referral"] = True
        if cl.role:
            tags.setdefault("role", cl.role)
        if cl.dim == "N" and (cl.elements or {}).get("scene"):
            tags.setdefault("scene", cl.elements["scene"])
        if cl.dim == "P" and (cl.elements or {}).get("method"):
            tags.setdefault("method", cl.elements["method"])
        if cl.dim == "A":
            tags["scope"] = cl.elements.get("specific_action") or cl.elements.get("document_scope") or ""
        if cl.dim == "C":
            tags.update({k: cl.elements[k] for k in ("competitor_status", "credibility", "end_date", "restricted_action") if k in cl.elements})
        return tags

    def _judge_side(self, note: Note, k, pair, first: Claim) -> Judged:
        """事实（三态）与“暂缓至某日”：只做引文校验。"""
        checks = []
        ok = bool(first.quote and first.quote in note.text and first.subject in (None, note.customer_id)
                  and not any(sep in first.quote for sep in self.val.get("quote_separators", []))
                  and self.grade_of(note, first) != "二手")
        if not ok:
            checks.append("引文不在原文中，不采用")
        value = int(first.value) if first.kind == "fact" else 1
        if first.kind == "fact" and ok:
            vals = [int(c.value) if c else None for c in pair]
            present = [x for x in vals if x is not None]
            if value not in (-1, 0, 1) or len(present) != 2 or present[0] != present[1]:
                value, ok = 0, False
                checks.append("两次抽取不一致，取 0")
            elif not all(c.quote and c.quote in note.text and self.grade_of(note, c) != "二手" for c in pair):
                value, ok = 0, False
                checks.append("事实缺少两次一手引文，取 0")
            else:
                terms = self.val.get("fact_terms", {}).get(first.name, {}).get(str(value), [])
                if not all(all(any(term in c.quote for term in group) for group in terms) for c in pair):
                    value, ok = 0, False
                    checks.append("引文不支持该事实的必要要素，取 0")
        tags = {}
        if first.kind == "defer":
            agreed = unique_date(first.quote, note.date.year)
            rule = self.defer_rule(note, first.quote)
            if first.until is not None and first.until != agreed and rule and first.until == rule[0]:
                tags = {"until_rule": rule[1]}  # 原文没写日期，期限是按 rules.yaml 补的假设推出来的
            elif first.until is None or first.until != agreed:
                ok = False
                checks.append("暂缓期限未能从引文确认")
        return Judged(
            note_id=note.id, customer_id=note.customer_id, dim=first.name if first.kind == "fact" else "defer",
            key=k[1], value=value if ok else 0, runs=[None if c is None else c.value for c in pair], checks=checks,
            grade=self.grade_of(note, first), fact_date=first.fact_date or note.date, valid_until=first.until,
            authority=0, quote=first.quote, speaker=first.speaker, role=first.role, kind=first.kind,
            until=first.until if ok else None, tags=tags,
        )

    def defer_rule(self, note: Note, quote: str) -> tuple[date, str] | None:
        """原文没写日期的暂缓说法 → （按规则推出的再问日期，规则说明）。规则在 rules.yaml validation.defer_rules，是我们补的假设。"""
        for rule in self.val.get("defer_rules") or []:
            if not all(term in (quote or "") for term in rule.get("terms", [])):
                continue
            if rule.get("until") == "next_month_first":
                return (note.date.replace(day=28) + timedelta(days=4)).replace(day=1), rule.get("label", "")
        return None

    # ----- 冲突裁决与客户状态 -----

    @staticmethod
    def scope_of(j: Judged) -> tuple[int, int, int]:
        """说话人的权限范围：总部继承、职务权限、是否一手。三项都不低于对方，才算“不低于”。"""
        return (int(j.origin == "inherit"), int(j.authority), int(j.grade != "二手"))

    @staticmethod
    def covers_scope(a: tuple, b: tuple) -> bool:
        return all(x >= y for x, y in zip(a, b))

    def _same_day(self, items: list[Judged]) -> tuple[int, Judged | None, str, list[Judged]]:
        """同一天的多条说法：先取权限范围最大的；同等权限时同号取更具体（绝对值大）的，一正一负或约定日不同取 0。"""
        scopes = {id(j): self.scope_of(j) for j in items}
        top = [j for j in items if not any(self.covers_scope(scopes[id(o)], scopes[id(j)])
                                           and scopes[id(o)] != scopes[id(j)] for o in items)]
        if len({scopes[id(j)] for j in top}) > 1:  # 同一天、权限范围不可比：按不同来源的旧规则合并
            return (*self._merge(top), top)
        corrections = [j for j in top if j.corrects]
        if corrections and len({(j.value, j.agreed_date) for j in corrections}) == 1:
            best = max(corrections, key=lambda j: j.fact_date)
            return best.value, best, "同等权限的新证据明确更正旧证据，采用新证据", [best]
        signs = {j.value > 0 for j in top}
        agreed = {j.agreed_date for j in top if j.agreed_date}
        if len(signs) > 1 or len(agreed) > 1:
            return 0, None, "同一天、同等权限的证据互相冲突，取 0", top
        best = max(top, key=lambda j: (abs(j.value), j.agreed_date is not None))
        return best.value, best, "", [best]

    @staticmethod
    def _merge(items: list[Judged]) -> tuple[int, Judged | None, str]:
        """权限范围不可比或后一条更低时：同值保留；同为正数取较高值（约定日须一致）；其余取 0。"""
        values = {j.value for j in items}
        dates = {j.agreed_date for j in items if j.agreed_date}
        if len(values) == 1 and len(dates) <= 1:
            return items[-1].value, max(items, key=lambda j: j.fact_date), ""
        if all(v > 0 for v in values) and len(dates) <= 1:
            best = max(items, key=lambda j: (j.value, j.fact_date))
            return best.value, best, ""
        return 0, None, "权限范围不能覆盖的证据互相冲突，取 0"

    def resolve_full(self, items: list[Judged]) -> tuple[int, Judged | None, str, list[tuple[Judged, Judged]]]:
        """同一客户、同一维度（同一范围）的多条有效证据，按事实日期依次裁决。

        - 同一天：见 _same_day。
        - 不同日期：后一条说话人的权限范围不低于此前保留的各条时，以后一条为准（不要求写“更正”），
          旧证据记为“已被某日的说法取代”；后一条更低或不可比时，按 _merge 合并。
        返回（取值，采用的证据，冲突说明，[(被取代的证据, 取代它的证据)]）。
        """
        live = [j for j in items if j.value != 0]
        if not live:
            return 0, None, "", []
        days = sorted({j.fact_date for j in live})
        value, best, why, kept = 0, None, "", []
        superseded: list[tuple[Judged, Judged]] = []
        for day in days:
            d_value, d_best, d_why, d_kept = self._same_day([j for j in live if j.fact_date == day])
            if not kept:
                value, best, why, kept = d_value, d_best, d_why, d_kept
                continue
            if any(o.origin == "inherit" for o in kept) and not any(n.origin == "inherit" for n in d_kept):
                continue  # 门店后来的说法不能覆盖仍然有效的总部决定
            if all(self.covers_scope(self.scope_of(n), self.scope_of(o)) for n in d_kept for o in kept):
                if d_best is not None:
                    superseded += [(o, d_best) for o in kept]
                value, best, why, kept = d_value, d_best, d_why, d_kept
                continue
            merged = kept + d_kept
            value, best, why = self._merge(merged)
            if not why and d_why:
                value, best, why = 0, None, d_why
            kept = merged
        return value, best, why, superseded

    def resolve(self, items: list[Judged]) -> tuple[int, Judged | None, str]:
        value, best, why, _ = self.resolve_full(items)
        return value, best, why

    def build_states(
        self, customers: dict[str, dict], judged: list[Judged], as_of: date,
    ) -> dict[str, "State"]:
        """customers：{id: {segment_id, pending_item, name}}。judged：全部有效（未撤回）证据。"""
        states = {cid: State(cid, c["segment_id"], c.get("pending_item", ""), c.get("name", "")) for cid, c in customers.items()}
        # 过期归 0。M2 的有效期截止日即约定日：约定日起不能用于新的锁定，但补录期内仍保持 2；
        # 补录期结束仍没有执行记录，M2 过期归 0，之前的 M1 也不再恢复。
        backfill = int(self.cfg.setting("m2_backfill_days", 3))
        live: list[Judged] = []
        for j in judged:
            if j.customer_id not in states or j.fact_date > as_of:
                continue
            st = states[j.customer_id]
            last_day = j.valid_until
            if last_day and j.kind == "dim" and j.dim == "M" and j.value == 2:
                last_day = last_day + timedelta(days=backfill)
            if j.value != 0 and last_day and last_day < as_of:
                st.expired.append(j)
                continue
            live.append(j)
        # 组织继承：总部写明覆盖范围的 A，只由被覆盖的门店继承
        for j in list(live):
            if j.kind == "dim" and j.dim == "A" and j.customer_id in self.orgs and j.covers:
                for store in j.covers:
                    if store in states and store in self.orgs[j.customer_id].get("members", []):
                        inh = Judged(**{**j.__dict__, "customer_id": store, "origin": "inherit",
                                        "checks": [*j.checks, f"继承自总部 {j.customer_id} 的授权（明确覆盖本店）"]})
                        live.append(inh)
        groups: dict[tuple[str, str, str], list[Judged]] = {}
        for j in live:
            st = states[j.customer_id]
            if j.kind == "fact":
                if j.value != 0:
                    st.facts[j.dim] = j.value
                continue
            if j.kind == "defer":
                if j.until and j.until > as_of and (st.defer_until is None or j.until > st.defer_until):
                    st.defer_until, st.defer_quote = j.until, j.quote
                    st.defer_rule = (j.tags or {}).get("until_rule", "")
                continue
            groups.setdefault((j.customer_id, j.dim, j.key), []).append(j)
        for (cid, dim, key), items in groups.items():
            st = states[cid]
            if dim == "M":
                expired = max((j.fact_date for j in st.expired if j.dim == "M" and j.key == key and j.value == 2),
                              default=date.min)
                items = [j for j in items if j.value != 1 or j.fact_date > expired]
            v, best, why, replaced = self.resolve_full(items)
            for old, by in replaced:
                if old is not by:
                    st.superseded.append((old, by))
            if why:
                scope = self.cfg.scope_label(dim, key)
                name = self.cfg.dims[dim].name if dim in self.cfg.dims else dim
                st.conflicts.append(f"{name}（{dim}{f' · {scope}' if scope else ''}）：{why}")
            st.evidence.setdefault(dim, []).extend(items)
            if dim == "M":
                st.m[key] = v
                if best:
                    st.m_label[key] = best.action or key
                    if best.agreed_date:
                        st.m_agreed[key] = best.agreed_date
                        if v == 2 and best.agreed_date <= as_of:
                            st.m_backfill[key] = best.agreed_date + timedelta(days=backfill)
            elif dim == "B":
                st.b[key] = v
            else:
                st.values[dim] = min(st.values.get(dim, v), v) if dim == "C" else v
            if best:
                st.tags.setdefault(dim, {}).update(best.tags)
                if dim == "C" and v == -3:
                    act = key
                    if act:
                        st.c_block[act] = best.valid_until
        for st in states.values():
            for d in self.dims:
                st.values.setdefault(d, 0)
            st.values["M"] = st.m_main()[1]
            # B 按“项目 + 预算周期”分别记录；单一展示值负数优先，结果与证据顺序无关
            negatives = [v for v in st.b.values() if v < 0]
            st.values["B"] = min(negatives) if negatives else max(st.b.values(), default=0)
            st.b_blocked = sorted(k for k, v in st.b.items() if v == -1)
            for kw in self.cfg.scope_doubt_keywords:
                if kw in st.pending_item:
                    st.tags.setdefault("N", {})["scope_doubt"] = True
        return states


@dataclass
class State:
    customer_id: str
    segment_id: str
    pending_item: str = ""
    name: str = ""
    values: dict[str, int] = field(default_factory=dict)
    m: dict[str, int] = field(default_factory=dict)  # 动作 → M
    m_label: dict[str, str] = field(default_factory=dict)
    m_agreed: dict[str, date] = field(default_factory=dict)
    m_backfill: dict[str, date] = field(default_factory=dict)  # 约定日已到、补录期内的 M2：保持 2，不能用于新锁定
    b: dict[str, int] = field(default_factory=dict)  # 项目|周期 → B
    b_blocked: list[str] = field(default_factory=list)  # B 为 -1 的“项目|周期”：只停后 60 天投入
    tags: dict[str, dict] = field(default_factory=dict)
    facts: dict[str, int] = field(default_factory=dict)
    c_block: dict[str, date | None] = field(default_factory=dict)
    defer_until: date | None = None
    defer_quote: str = ""
    defer_rule: str = ""  # 期限按 rules.yaml 的 defer_rules 推出时，写规则说明（如“下月初”）
    evidence: dict[str, list[Judged]] = field(default_factory=dict)
    expired: list[Judged] = field(default_factory=list)
    conflicts: list[str] = field(default_factory=list)
    superseded: list = field(default_factory=list)  # [(被取代的证据, 取代它的证据)]：后来同等或更高权限的说法为准

    def m_main(self) -> tuple[str | None, int]:
        if not self.m:
            return None, 0
        k = max(self.m, key=lambda x: (abs(self.m[x]), self.m[x]))
        return k, self.m[k]

    def dim(self, d: str, action: str | None = None) -> int:
        if d == "M":
            return self.m.get(action, 0) if action else self.values.get("M", 0)
        return self.values.get(d, 0)


# ---------- 关卡 ----------


@dataclass
class Gap:
    kind: str  # dim / fact / done / chain_done / org
    name: str  # 维度或事实名
    have: int
    need: int
    action: str
    cond: str
    shared: bool = False
    prepare_for: str | None = None


@dataclass
class Ctx:
    as_of: date
    done: set = field(default_factory=set)  # {(action, customer)}
    states: dict = field(default_factory=dict)
    contacts: dict = field(default_factory=dict)  # customer → [ {date, channel, person, outcome} ]
    approved: set = field(default_factory=set)  # {(action, customer)}
    committed: set = field(default_factory=set)  # {(action, customer)} 已锁定或已发生
    paused_actions: dict = field(default_factory=dict)  # 客群暂停：action → reason
    remaining: dict = field(default_factory=dict)  # 动作 → 资源账剩余次数（含名额追加）；未列出视为不限


class Gates:
    def __init__(self, eng: Engine):
        self.eng = eng
        self.cfg = eng.cfg
        dims, facts = set(eng.dims), set(self.cfg.facts)
        self.parsed = {
            aid: {part: [self._parse(c, dims, facts) for c in getattr(g, part)] for part in ("reserve", "lock", "prepare")}
            for aid, g in self.cfg.actions.items()
        }
        self.common = [self._parse(c, dims, facts) for c in self.cfg.lock_common]

    @staticmethod
    def _parse(c, dims, facts):
        if isinstance(c, dict):
            return {"if": parse_cond(c["if"], dims, facts), "then": [parse_cond(x, dims, facts) for x in c.get("then", [])]}
        return parse_cond(c, dims, facts)

    def applies(self, aid: str, st: State) -> bool:
        """动作适用于这家客户：动作目录里同一客群，且关卡里的组织角色条件（org:）都满足。"""
        info = self.eng.catalog.get(aid)
        if info is None:
            return False
        if info.get("segment_id") != st.segment_id:
            return False
        return all(self.org_role(c.name, st.customer_id) for c in self.org_conds(aid))

    def org_conds(self, aid: str) -> list[Cond]:
        """预留关卡和锁定关卡里顶层的组织角色条件。"""
        parts = self.parsed.get(aid, {})
        return [c for part in ("reserve", "lock") for c in parts.get(part, [])
                if isinstance(c, Cond) and c.kind == "org"]

    def org_role(self, role: str, cid: str) -> bool:
        if role == "hq":
            return cid in self.eng.orgs
        return cid in self.eng.member_of  # store

    def value(self, c: Cond, st: State, aid: str, ctx: Ctx) -> int | bool:
        if c.kind == "org":
            return self.org_role(c.name, st.customer_id)
        if c.kind == "fact":
            return st.facts.get(c.name, 0)
        if c.kind == "done":
            return (c.name, st.customer_id) in ctx.done
        if c.kind == "chain_done":
            org = self.eng.member_of.get(st.customer_id) or (st.customer_id if st.customer_id in self.eng.orgs else None)
            if org is None:
                return (c.name, st.customer_id) in ctx.done
            members = {org, *self.eng.orgs[org].get("members", [])}
            return any((c.name, m) in ctx.done for m in members)
        if c.name == "C" and c.op in ("!=", "==") and c.value == -3:
            return -3 if (c.action or aid) in st.c_block else max(st.dim("C"), -2)
        if c.name == "A" and c.value >= 2 and st.dim("A") >= 2:
            _, granted, _ = self.eng.resolve(st.evidence.get("A", []))
            scope = (granted.tags or {}).get("scope", "") if granted else ""
            target = c.action or aid
            if not any(label in scope and self.eng.map_action(label, st.segment_id) == target
                       for label in [target, *self.cfg.m_actions]):
                return 1
        return st.dim(c.name, c.action or aid if c.name == "M" else None)

    def check(self, c: Cond, st: State, aid: str, ctx: Ctx) -> bool:
        v = self.value(c, st, aid, ctx)
        if c.kind in ("done", "chain_done", "org"):
            return bool(v)
        return _cmp(int(v), c.op, c.value)

    def eval(self, conds, st: State, aid: str, ctx: Ctx) -> list[Gap]:
        gaps = []
        for c in conds:
            if isinstance(c, dict):
                if self.check(c["if"], st, aid, ctx):
                    gaps += self.eval(c["then"], st, aid, ctx)
                continue
            if self.check(c, st, aid, ctx):
                continue
            v = self.value(c, st, aid, ctx)
            need = c.value if c.value is not None else 1
            if c.op == "!=" and c.kind == "fact":
                need = 1
            if c.op == "!=" and c.kind == "dim":
                need = 0
            gaps.append(Gap(c.kind, c.name, int(v) if not isinstance(v, bool) else int(v), need, c.action or aid, c.raw,
                            shared=c.kind == "chain_done"))
        return gaps

    def reserve(self, aid, st, ctx) -> list[Gap]:
        gaps = self.eval(self.parsed[aid]["reserve"], st, aid, ctx)
        needs_m = any(c.kind == "dim" and c.name == "M" for c in self.parsed[aid]["reserve"] if isinstance(c, Cond))
        if needs_m and st.m.get(aid, 0) >= 1 and not any(
                j.key == aid and j.value == st.m[aid] and j.grade != "二手" for j in st.evidence.get("M", [])):
            gaps.append(Gap("dim", "M", 0, 1, aid, "一手意向"))
        if aid in st.c_block:
            gaps.append(Gap("dim", "C", -3, 0, aid, "C!=-3"))
        return gaps

    def lock(self, aid, st, ctx) -> list[Gap]:
        return self.eval(self.parsed[aid]["lock"] + self.common, st, aid, ctx)

    def can_lock(self, aid, st, ctx):
        agreed = st.m_agreed.get(aid)
        return (self.applies(aid, st) and not self.lock(aid, st, ctx)
                and aid not in ctx.paused_actions and agreed and agreed > ctx.as_of
                and (aid, st.customer_id) in ctx.approved)

    def prepare(self, aid, st, ctx) -> list[Gap]:
        return self.eval(self.parsed[aid]["prepare"], st, aid, ctx)


# ---------- 行动判定与核实任务 ----------


@dataclass
class Decision:
    customer_id: str
    kind: str  # 合规阻断 / 归档 / 转向 / 暂停 / 加码 / 核实 / 维持
    label: str
    reserve_action: str | None = None
    lockable: list[str] = field(default_factory=list)
    reservable: list[str] = field(default_factory=list)
    target: str | None = None
    reason: str = ""
    until: date | None = None
    tasks: list[dict] = field(default_factory=list)
    stage: str = "S0"
    stage_name: str = ""
    rank: float = 0.0
    no_response: dict = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)
    refused: list[str] = field(default_factory=list)  # 客户一手明确拒绝（M=-1）且之后没有新回应的动作
    budget_blocked: list[str] = field(default_factory=list)  # B 为 -1 的“项目|周期”


class Decider:
    def __init__(self, eng: Engine):
        self.eng = eng
        self.cfg = eng.cfg
        self.gates = Gates(eng)
        self.q = self.cfg.questions

    # ----- 阶段与客户得分 -----

    def stage(self, st: State) -> tuple[str, str]:
        dims, facts = set(self.eng.dims), set(self.cfg.facts)
        for s in self.cfg.stages:
            if "all" in s:
                m_actions = s.get("m_actions", [])
                agreed = not m_actions or any(st.m.get(action, 0) >= 2 for action in m_actions)
                if agreed and all(_cmp(st.dim(c.name), c.op, c.value) for c in
                                  (parse_cond(x, dims, facts) for x in s["all"])):
                    return s["id"], s["name"]
            elif "any_positive" in s:
                if any(st.dim(d) > 0 for d in s["any_positive"]):
                    return s["id"], s["name"]
            else:
                return s["id"], s["name"]
        return "S0", ""

    def rank(self, st: State, action: str | None = None) -> float:
        """原始分：八个维度的等级直接相加，不设维度权重；给了动作时「下一步承诺」取这个动作的那一项。
        分级、关卡和核实任务排序都用它；排方案时另乘客群权重（services/weights.py）。"""
        total = 0.0
        for d in self.eng.dims:
            total += st.dim(d, action) if d == "M" and action else st.dim(d)
        return round(total, 3)

    # ----- 无回应 -----

    def no_response(self, st: State, ctx: Ctx) -> dict:
        rule = self.cfg.no_response
        logs = sorted(ctx.contacts.get(st.customer_id, []), key=lambda x: x["date"])
        window = int(rule.get("window_days", 30))
        gap = int(rule.get("min_gap_days", 7))
        answered = [x for x in logs if x["outcome"] == "answered"]
        last_answer = max((x["date"] for x in answered), default=None)
        # 联系对象原文没写（person 为空）也照样计数：样例的“暂无回应”按题目记 1 次；页面上新记联系时仍要求填写联系对象
        tries = [x for x in logs if x["outcome"] == "no_answer" and x.get("channel")
                 and x["date"] <= ctx.as_of and (last_answer is None or x["date"] > last_answer)]
        need_switch = bool(rule.get("require_switch_when_alt")) and st.facts.get("alt_contact", 0) == 1
        required = int(rule.get("min_contacts", 3))
        best, fallback, since = 0, 0, None
        for i, first in enumerate(tries):
            identity = (first["person"], first["channel"])
            chain = [(first["date"], 1, 0)]
            for other in tries[i + 1:]:
                logged = other["date"]
                if (logged - first["date"]).days > window:
                    break
                changed = (other["person"], other["channel"]) != identity
                eligible = [(n, s) for prior, n, s in chain if (logged - prior).days >= gap]
                if not eligible:
                    continue
                count = max(n for n, _ in eligible) + 1
                switched_count = count if changed else max((s + 1 for _, s in eligible if s), default=0)
                chain.append((logged, count, switched_count))
                if (switched_count if need_switch else count) >= required and (since is None or logged < since):
                    since = logged
            if (ctx.as_of - first["date"]).days <= window:
                best = max(best, *(n for _, n, _ in chain))
                fallback = max(fallback, *(s for _, _, s in chain))
        return {"valid_contacts": best, "required": required, "met": since is not None, "since": since,
                "asked_no_answer": sum((ctx.as_of - x["date"]).days <= window for x in tries),
                "switched": fallback >= required, "logged": len(logs),
                # unnamed：联系对象原文没写的记录数；notes：记录的来历说明（如“按题目「暂无回应」记 1 次”）
                "unnamed": sum(not x.get("person") for x in logs),
                "notes": [x["note"] for x in logs if x.get("note")]}

    # ----- 判定 -----

    def has_forward(self, st: State) -> bool:
        """推进信号：除“只要资料 / 听介绍”这类低成本诉求和单纯的头衔以外的任何非 0 取值。"""
        for d, v in st.values.items():
            if d in ("M", "K", "C"):
                continue
            if v != 0:
                return True
        if st.values.get("C", 0) < 0:
            return True
        if (st.tags.get("K") or {}).get("referral") and st.values.get("K", 0) > 0:
            return True
        for key, v in st.m.items():
            if v == 0:
                continue
            spec = self.eng.m_spec(st.m_label.get(key, key))
            if v >= 3 or not spec.get("low_cost"):
                return True
        return False

    def actions_for(self, st: State) -> list[str]:
        path = self.cfg.paths.get(st.segment_id, [])
        if st.customer_id in self.eng.member_of:
            path = self.cfg.paths.get("stores", path)
        acts = [a for a in path if self.gates.applies(a, st)]
        acts += [a for a in self.cfg.actions if a not in acts and self.gates.applies(a, st)]
        return acts

    def refused(self, st: State, ctx: Ctx) -> list[str]:
        """客户一手明确拒绝的动作（M=-1）。拒绝之后触达日志里有新的答复，才视为出现新回应。"""
        out = []
        for aid, v in st.m.items():
            if v != -1 or aid not in self.cfg.actions:
                continue
            since = max((j.fact_date for j in st.evidence.get("M", []) if j.key == aid and j.value == -1),
                        default=date.min)
            if not any(x["outcome"] == "answered" and x["date"] > since for x in ctx.contacts.get(st.customer_id, [])):
                out.append(aid)
        return out

    def _conds(self, aid: str) -> list[Cond]:
        out = []
        for part in ("reserve", "lock"):
            for c in self.gates.parsed[aid][part]:
                out += [c["if"], *c["then"]] if isinstance(c, dict) else [c]
        return out

    def turn_options(self, st: State, ctx: Ctx, refused: list[str]) -> list[tuple[str, list[Gap]]]:
        """客户拒绝某个动作后可转的动作：适用于本客户、关卡里的前置动作已完成、没有被否定挡住、资源账还有余量。
        返回 [(动作, 缺的预留条件)]，按缺的条件少、动作目录顺序排列。"""
        order = list(self.cfg.actions)
        out = []
        for aid in self.actions_for(st):
            if aid in refused or (aid, st.customer_id) in ctx.committed or aid in ctx.paused_actions:
                continue
            if aid in ctx.remaining and ctx.remaining[aid] <= 0:
                continue
            if aid in st.c_block:
                continue
            blocked = False
            for c in self._conds(aid):
                if c.kind == "dim" and c.op in (">=", ">") and st.dim(c.name, aid if c.name == "M" else None) == -1:
                    blocked = True
            gaps = self.gates.reserve(aid, st, ctx)
            if blocked or any(g.kind in ("done", "chain_done", "org") for g in gaps):
                continue
            out.append((aid, gaps))
        return sorted(out, key=lambda x: (len(x[1]), order.index(x[0])))

    def decide(self, st: State, ctx: Ctx) -> Decision:
        g = self.gates
        acts = self.actions_for(st)
        refused = self.refused(st, ctx)
        reservable = [a for a in acts if (a, st.customer_id) not in ctx.committed and a not in refused
                      and not g.reserve(a, st, ctx)]
        lockable = [a for a in reservable if g.can_lock(a, st, ctx)]
        d = Decision(st.customer_id, "维持", "维持", reservable=reservable, lockable=lockable, refused=refused)
        refused_text = "、".join(self._short(a) for a in refused)
        d.stage, d.stage_name = self.stage(st)
        d.rank = self.rank(st)
        nr = self.no_response(st, ctx)
        d.no_response = nr
        f = st.facts
        if f.get("compliance_block", 0) == 1:
            d.kind, d.label, d.reason = "合规阻断", "合规阻断", "存在合规阻断事项，所有动作停止"
        elif st.dim("N") == -1 and f.get("alt_scene", 0) != 1:
            d.kind, d.label, d.reason = "归档", "归档：需求明确不需要且无替代场景", "重启条件：出现新回应或实质性新证据"
        elif f.get("refuse_contact", 0) == 1:
            d.kind, d.label, d.reason = "归档", "归档：明确拒绝联系（一直停）", "不自动重开"
        elif nr["met"]:
            d.kind, d.label, d.reason = "归档", "归档：无回应达到规则", "只有新回应才重开；60 天时最多提醒一次"
        elif st.dim("N") == -1 and f.get("alt_scene", 0) == 1:
            d.kind, d.label = "转向", "转向：原场景已否定，核实替代场景"
        elif st.dim("P") == -1 or st.dim("K") == -1:
            if f.get("alt_route", 0) == 1:
                d.kind, d.label = "转向", "转向：原路径走不通，改走替代路线"
            else:
                d.kind, d.label = "暂停", "暂停：原路径走不通，先核实是否有合规替代路线"
        elif st.defer_until and st.defer_until > ctx.as_of:
            d.kind, d.until = "暂停", st.defer_until
            if st.defer_rule:
                d.label = f"暂停，按规则 {st.defer_until.isoformat()} 再问"
                d.reason = f"原文：{st.defer_quote}；按规则{st.defer_rule}（{st.defer_until.isoformat()}）再问"
            else:
                d.label = f"暂停，{st.defer_until.isoformat()} 自动重开核实"
                d.reason = f"暂缓至 {st.defer_until.isoformat()}（{st.defer_quote}）"
        elif st.c_block and not reservable:
            act, until = next(iter(st.c_block.items()))
            scope = self.cfg.scope_label("C", act) or "相关行动"
            d.kind, d.until, d.label = "暂停", until, f"暂停：{scope}受排他或档期限制"
        elif reservable:
            a = reservable[0]
            d.reserve_action, d.target = a, a
            gate = self.cfg.actions[a]
            if gate.verify_action:
                m2 = self._gap_label_m2(a)
                d.kind, d.label = "核实", f"核实：可排 {a}，{m2}后执行"
            else:
                d.kind = "加码"
                d.label = f"加码：{'可排可执行' if a in lockable else '可排'} {a}"
            if refused:
                d.label += f"（客户拒绝{refused_text}，转向）"
                d.reason = f"客户明确拒绝{refused_text}，主行动转向可行的 {a}；出现新回应前不再约{refused_text}"
        elif refused and (options := self.turn_options(st, ctx, refused)):
            aid, gaps = options[0]
            d.kind, d.target = "转向", aid
            d.label = f"转向：客户拒绝{refused_text}，改走{self._short(aid)}（{aid}）"
            d.reason = (f"客户明确拒绝{refused_text}；{aid} 没有被否定挡住、资源账有余量，"
                        f"还差 {len(gaps)} 项排入条件，先核实补齐；出现新回应前不再约{refused_text}")
        elif refused:
            d.kind, d.label = "维持", f"维持：客户拒绝{refused_text}，只做低成本接触"
            d.reason = f"客户明确拒绝{refused_text}，暂无可转的动作；出现新回应前不再约{refused_text}"
        elif self.has_forward(st) or st.expired:
            d.kind = "核实"
            method = self._method(st)
            d.label = f"核实：{method}" if method else "核实"
        else:
            d.kind = "维持"
            if nr["logged"] and not any(st.values.values()):
                d.label = "维持（只按触达日志计数）"
            else:
                method = self._method(st, low_cost=True)
                d.label = f"维持：{method}" if method and method != "发资料" else "维持"
        if st.b_blocked:
            d.budget_blocked = list(st.b_blocked)
            scopes = "、".join(self.cfg.scope_label("B", k) for k in st.b_blocked)
            d.notes.append(f"预算（{scopes}）：本周期无预算，推进商机、促成成交不排这家客户，筛选意向照常")
        d.tasks = self.tasks(st, d, ctx)
        return d

    def _gap_label_m2(self, aid: str) -> str:
        short = self.cfg.actions[aid].short or aid
        return f"约定{short}时间（M2）"

    def _method(self, st: State, low_cost: bool = False) -> str:
        best = None
        for key, v in sorted(st.m.items(), key=lambda kv: -kv[1]):
            if v <= 0:
                continue
            spec = self.eng.m_spec(st.m_label.get(key, key))
            if spec.get("catalog", {}).get(st.segment_id):
                continue
            if bool(spec.get("low_cost")) != low_cost and not (v >= 3):
                continue
            if spec.get("method"):
                best = spec["method"]
                break
        return best or ""

    def target_for(self, st: State, d: Decision) -> str | None:
        if d.reserve_action:
            return d.reserve_action
        if d.kind == "转向" and d.refused and d.target:
            return d.target
        for key, v in sorted(st.m.items(), key=lambda kv: -kv[1]):
            if v <= 0:
                continue
            spec = self.eng.m_spec(st.m_label.get(key, key))
            act = (spec.get("leads_to") or {}).get(st.segment_id) or self.eng.map_action(st.m_label.get(key, key), st.segment_id)
            if act and act not in d.refused and self.gates.applies(act, st):
                return act
        acts = [a for a in self.actions_for(st) if a not in d.refused]
        return acts[0] if acts else None

    # ----- 核实任务 -----

    def _short(self, aid: str | None) -> str:
        if not aid:
            return ""
        g = self.cfg.actions.get(aid)
        return (g.short or g.name) if g else aid

    def _q(self, *path, default="", **fmt) -> str:
        node: Any = self.q
        for p in path:
            if not isinstance(node, dict) or p not in node:
                return default.format(**fmt) if default else ""
            node = node[p]
        return str(node).format(**fmt) if isinstance(node, str) else default

    def sales_items(self, st: State) -> list[dict]:
        out = []
        for raw in re.split(r"[；;]", st.pending_item or ""):
            text = raw.strip()
            if not text:
                continue
            dim = None
            for dname, words in self.cfg.pending_vocab.items():
                if any(w in text for w in words):
                    dim = dname
                    break
            out.append({"dim": dim, "text": text, "low": any(w in text for w in self.cfg.low_priority_pending)})
        return out

    def tasks(self, st: State, d: Decision, ctx: Ctx) -> list[dict]:
        if d.kind in ("合规阻断",) or (d.kind == "归档" and "无回应" not in d.label):
            return []
        g = self.gates
        gaps: list[Gap] = []
        no_signal = not any(v for v in st.values.values()) and not st.m
        if no_signal and d.no_response["logged"]:
            return [self._task(st, d, "contact_log", "contact_log", t, star=True) for t in self.q.get("contact_log", [])]
        target = self.target_for(st, d)
        d.target = target
        forward = self.has_forward(st)
        risk_only = forward and not self.has_forward(State(st.customer_id, st.segment_id, values={**st.values, "C": 0},
                                                             m=st.m, m_label=st.m_label, tags=st.tags))
        if d.kind == "转向" and d.refused and target:
            # 拒绝后转向：对可转动作缺的预留条件派核实任务
            gaps += [x for x in g.reserve(target, st, ctx) if x.kind not in ("done", "chain_done", "org")]
        elif d.reserve_action:
            gaps += g.lock(target, st, ctx)
            for f in self.cfg.actions[target].follow:
                for gp in g.prepare(f, st, ctx):
                    gp.prepare_for = f
                    gaps.append(gp)
            if any(gp.name == "N" and gp.need == 3 for gp in gaps):
                gaps = [gp for gp in gaps if gp.name != "demo_script"]
        elif d.kind == "维持":
            if st.dim("N") < 2 and not d.refused:
                gaps.append(Gap("dim", "N", st.dim("N"), 2, target or "", "N>=2"))
        elif forward and target and not risk_only:
            rg = g.reserve(target, st, ctx)
            if any(x.kind == "dim" and x.name == "K" for x in rg):
                gaps += [Gap("dim", "K", st.dim("K"), 2, target, "K>=2")]
                gaps[-1].cond = "contact_first"
            else:
                doubt = (st.tags.get("N") or {}).get("scope_doubt")
                gaps += [x for x in rg if not (doubt and x.name == "M")]
                if st.dim("N") < 2 and not any(x.name == "N" for x in gaps):
                    gaps.append(Gap("dim", "N", st.dim("N"), 2, target, "N>=2"))
                if 1 <= st.dim("K") < 2:
                    gaps.append(Gap("dim", "K", st.dim("K"), 2, target, "K>=2"))
        if st.dim("C") < 0 and st.dim("C") > -3:
            gaps.append(Gap("dim", "C", st.dim("C"), 1, target or "", "C"))
        if d.kind == "暂停" and (st.dim("P") == -1 or st.dim("K") == -1):
            gaps.append(Gap("fact", "alt_route", st.facts.get("alt_route", 0), 1, target or "", "fact:alt_route"))
        for j in st.expired:
            gaps.append(Gap("dim", j.dim, j.value, j.value, target or "", "expired"))
        # 被拒绝的动作：出现新回应前不再派“能否约”之类的任务
        gaps = [x for x in gaps if x.action not in d.refused and x.prepare_for not in d.refused]
        # 门店：总部授权是共享缺口，只派给总部
        hq = self.eng.member_of.get(st.customer_id)
        gaps = [x for x in gaps if not (hq and x.kind == "chain_done")]
        if hq and st.dim("A") < 2:
            gaps.append(Gap("dim", "A", st.dim("A"), 2, target or "", "shared", shared=True))
        return self._to_tasks(st, d, gaps, ctx)

    def _merge(self, gaps: list[Gap]) -> list[Gap]:
        """同一维度只留一条（取更高的目标级）；同一动作同时缺 K 与 M 时合并为“对接人和日期”。"""
        out: dict[tuple, Gap] = {}
        for gp in gaps:
            if gp.kind == "done":
                continue
            key = (gp.kind, gp.name, gp.cond == "expired", gp.shared, gp.name == "N" and gp.need >= 3)
            cur = out.get(key)
            if cur is None or (gp.need > cur.need and gp.prepare_for is None) or (cur.prepare_for and not gp.prepare_for):
                if cur is not None and cur.cond == "contact_first":
                    continue
                out[key] = gp
        return list(out.values())

    def _to_tasks(self, st: State, d: Decision, gaps: list[Gap], ctx: Ctx) -> list[dict]:
        gaps = self._merge(gaps)
        sales = self.sales_items(st)
        sales_dims = {s["dim"] for s in sales if s["dim"]}
        hq = self.eng.member_of.get(st.customer_id)
        tasks: list[dict] = []
        scope_doubt = (st.tags.get("N") or {}).get("scope_doubt")
        k = next((x for x in gaps if x.kind == "dim" and x.name == "K" and x.cond != "contact_first" and not x.shared), None)
        m = next((x for x in gaps if x.kind == "dim" and x.name == "M" and x.need >= 2 and x.cond != "expired"), None)
        merged = set()
        if k and m and k.action == m.action or (k and m and d.reserve_action):
            text = self._q("KM", short=self._short(m.action))
            if self.cfg.actions.get(m.action, ActionGate(name="")).verify_action:
                text = f"牵头人的职责（K2）和约定{self._short(m.action)}时间（M2）"
            tasks.append(self._task(st, d, "K", "K2+M2", text, star=True, action=m.action, dims=["K", "M"]))
            merged = {id(k), id(m)}
        for gp in gaps:
            if id(gp) in merged:
                continue
            if gp.name in sales_dims and gp.name not in self.cfg.keep_star_with_sales and not (
                    gp.name == "N" and (st.tags.get("N") or {}).get("scope_doubt")) and gp.cond != "expired":
                continue
            text, dim = self._gap_text(st, gp, d)
            if not text:
                continue
            if gp.shared and hq:
                tasks.append(self._task(st, d, "A", "shared_ref", self._q("A", "shared_ref", hq=hq), star=True,
                                        shared_to=hq, dispatch=False))
                continue
            tasks.append(self._task(st, d, dim, f"{gp.name}{gp.need}", text, star=True, action=gp.prepare_for or gp.action))
        for s in sales:
            if s["dim"] == "M" and d.refused:
                continue
            if s["dim"] == "N" and scope_doubt and any("N" in t["dims"] for t in tasks):
                task = next(t for t in tasks if "N" in t["dims"])
                task["question"] = f"{s['text']}：{task['question']}"
                continue
            if hq and s["dim"] == "A":
                tasks.append(self._task(st, d, "A", "shared_ref", f"{s['text']}（只派给 {hq}）", star=False,
                                        shared_to=hq, dispatch=False))
                continue
            tasks.append(self._task(st, d, s["dim"] or "N", "sales", s["text"] + ("（排在后面）" if s["low"] else ""),
                                    star=False, low=s["low"]))
        # 去掉重复的共享引用
        seen, out = set(), []
        for t in tasks:
            sig = (t["key"], t["question"]) if t["key"] != "shared_ref" else ("shared_ref",)
            if sig in seen:
                continue
            seen.add(sig)
            out.append(t)
        return out

    def _gap_text(self, st: State, gp: Gap, d: Decision) -> tuple[str, str]:
        short = self._short(gp.action)
        suffix = self._q("prepare_suffix", action=gp.prepare_for) if gp.prepare_for else ""
        if gp.cond == "expired":
            if gp.name == "defer":
                return "暂缓期限已到，重新核实下一步安排", "M"
            dim = self.eng.dims.get(gp.name)
            label = dim.name if dim else self.cfg.facts.get(gp.name, {}).get("name", "相关事实")
            return self._q("expired", dim=label), gp.name
        if gp.kind == "fact":
            fact = self.cfg.facts.get(gp.name, {})
            return fact.get("question") or f"核实{fact.get('name') or '相关事实'}", gp.name
        if gp.kind in ("done", "chain_done"):
            return f"核实是否已完成{self._short(gp.name)}", "M"
        n = gp.name
        if n == "N":
            if gp.need >= 3:
                scene = ""
                for j in st.evidence.get("N", []):
                    scene = scene or ((j.tags or {}).get("scene") or "")
                return self._q("N", "3", scene=scene or "") + suffix, "usage"
            if (st.tags.get("N") or {}).get("scope_doubt"):
                return self._q("N", "scope_doubt"), "N"
            if self.eng.member_of.get(st.customer_id):
                given = any(v >= 3 for v in st.m.values())
                return self._q("N", "workflow_given" if given else "workflow_missing"), "N"
            return self._q("N", str(min(max(gp.have, 0), 1))) + suffix, "N"
        if n == "K":
            if gp.cond == "contact_first":
                if any(w in st.pending_item for w in self.cfg.pending_vocab.get("K", [])):
                    return self._q("K", "contact_first", short=short), "K"
                return self._q("K", "1"), "K"
            if (st.tags.get("K") or {}).get("referral") and st.dim("K") >= 1:
                return self._q("K", "referral"), "K"
            if gp.need <= 1:
                return self._q("K", "1"), "K"
            return self._q("K", "2", short=short) + suffix, "K"
        if n == "M":
            if d.kind == "暂停":
                return self._q("M", "2", short=short) + suffix, "M"
            if gp.have == 0 and (st.tags.get("K") or {}).get("referral") and st.dim("M") == 0:
                return self._q("M", "referred_date"), "M"
            return self._q("M", "1" if gp.have < 1 else "2", short=short) + suffix, "M"
        if n == "D" and gp.prepare_for:
            return self._q("D", "prepare", short=short) + suffix, "D"
        if n == "C":
            return self._q("C", str(max(gp.have, -2))), "C"
        level = str(gp.need)
        text = self._q(n, level, short=short)
        if not text:
            text = f"{self.eng.dims[n].name}达到 {self.eng.dims[n].label(gp.need)}"
        return text + suffix, n

    def _task(self, st: State, d: Decision, dim: str, key: str, question: str, *, star: bool, action: str | None = None,
              dims: list[str] | None = None, shared_to: str | None = None, dispatch: bool = True, low: bool = False) -> dict:
        roles = {**self.cfg.ask_roles.get("default", {}), **self.cfg.ask_roles.get(st.segment_id, {})}
        if dim == "K" and (st.tags.get("K") or {}).get("referral"):
            role = "引荐人或被引荐人"
        elif dim == "contact_log":
            role = "原联系人，或合规的替代对象"
        else:
            role = roles.get(dim, roles.get("K", ""))
        return {
            "customer_id": st.customer_id, "key": key, "dims": dims or [dim], "question": question,
            "ask_role": role, "team": self.cfg.teams.get(dim, "销售"), "star": star, "action": action,
            "shared_to": shared_to, "dispatch": dispatch, "low": low,
        }

    # ----- 共享缺口：整个客群共有的，只派给决策方一次 -----

    def shared_tasks(self, decisions: dict[str, Decision], states: dict[str, State]) -> None:
        for org_id, org in self.eng.orgs.items():
            members = [m for m in org.get("members", []) if m in decisions]
            needing = [m for m in members if any(t["shared_to"] == org_id for t in decisions[m].tasks)]
            if not needing or org_id not in decisions:
                continue
            hq = decisions[org_id]
            if hq.kind in ("归档", "合规阻断") or any(t["key"] == "shared" for t in hq.tasks):
                continue
            hq.tasks.append({
                "customer_id": org_id, "key": "shared", "dims": ["A"], "question": self._q("A", "shared"),
                "ask_role": self.cfg.ask_roles.get(states[org_id].segment_id, {}).get("A", "总部对接人"),
                "team": self.cfg.teams.get("A", "销售"), "star": True, "action": "R6", "shared_to": None,
                "dispatch": True, "low": False, "covers": needing,
            })

    def prioritize(self, decisions: dict[str, Decision], states: dict[str, State], as_of: date,
                   reserve_until: dict[str, date] | None = None) -> list[dict]:
        """全部核实任务排序：总部共享缺口优先；再按主行动、排序分；期限默认 7 天、不晚于预留失效日。"""
        order = {"加码": 1, "核实": 2, "暂停": 3, "转向": 2, "维持": 4, "归档": 5, "合规阻断": 6}
        due_days = int(self.cfg.setting("task_due_days", 7))
        out = []
        for cid, d in decisions.items():
            for t in d.tasks:
                due = as_of + timedelta(days=due_days)
                ru = (reserve_until or {}).get(cid)
                if ru and ru < due:
                    due = ru
                t["due_date"] = due
                is_hq = cid in self.eng.orgs and t["key"] == "shared"
                t["priority_key"] = (0 if is_hq else 1, 1 if t.get("low") else 0, 1 if not t["dispatch"] else 0,
                                     order.get(d.kind, 9), -self.rank(states[cid], d.target), cid)
                out.append(t)
        out.sort(key=lambda t: t["priority_key"])
        for i, t in enumerate(out, 1):
            t["priority"] = i
            t.pop("priority_key", None)
        return out


# ---------- 第 8 节：次数上限核算与增投 ----------


def capacity(actions: list[dict], used: dict[str, int], budget: float, spent: float, ratio: float,
             quota_additions: list[dict] | None = None) -> dict:
    """actions：[{id, segment_id, unit_cost, cap}]；used：已用（含预留）次数。"""
    extra = {q["action"]: int(q.get("extra", 0)) for q in (quota_additions or [])}
    rows, by_seg = [], {}
    full_core = full_all = 0.0
    for a in actions:
        cap = (a["cap"] or 0) + extra.get(a["id"], 0)
        full = round(a["unit_cost"] * cap, 2)
        left = max(cap - used.get(a["id"], 0), 0)
        remain = round(a["unit_cost"] * left, 2)
        rows.append({**a, "cap": cap, "full": full, "used": used.get(a["id"], 0), "left": left, "remain": remain})
        full_all += full
        if not a.get("verify_action"):
            full_core += full
            by_seg[a["segment_id"]] = round(by_seg.get(a["segment_id"], 0) + remain, 2)
    balance = max(round(budget - spent, 2), 0)
    return {
        "rows": rows, "full_core": round(full_core, 2), "full_all": round(full_all, 2), "by_segment": by_seg,
        "allocable": balance, "concentration_cap": round(balance * ratio, 2),
        "segment_cap": {s: round(min(v, balance * ratio), 2) for s, v in by_seg.items()},
    }
