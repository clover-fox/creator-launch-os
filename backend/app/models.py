"""数据库表定义（SQLModel）。"""

from __future__ import annotations

from datetime import date, datetime
from enum import Enum
from typing import Any, Optional

from sqlalchemy import JSON, Column, UniqueConstraint
from sqlmodel import Field, SQLModel


def now() -> datetime:
    """带本地时区的当前时间（SQLModel 要求时区信息）。"""
    return datetime.now().astimezone()


class RoadshowVideo(SQLModel, table=True):
    """只保存视频元数据。上传后通过 COS 的 HEAD 校验才能加入路演。"""

    id: str = Field(primary_key=True)
    bucket: str
    region: str
    object_key: str
    name: str
    size: int
    content_type: str
    created_at: datetime = Field(default_factory=now)
    uploaded: bool = False
    published: bool = False


class ActionCategory(str, Enum):
    EVENT = "EVENT"  # 客户活动
    DEEP = "DEEP"  # 深度评估或培训


class TaskStatus(str, Enum):
    TODO = "TODO"
    DOING = "DOING"
    DONE = "DONE"
    CANCELLED = "CANCELLED"


class PhaseLimit(SQLModel, table=True):
    """资源上限。scope=ALL 表示整个周期（90 天），scope=FIRST 表示首轮。"""

    id: str = Field(primary_key=True)  # ALL / FIRST
    name: str
    days: int
    budget_wan: Optional[float] = None
    person_days_cap: Optional[float] = None
    event_cap: Optional[int] = None
    deep_cap: Optional[int] = None


class Segment(SQLModel, table=True):
    id: str = Field(primary_key=True)  # E01
    name: str
    known_signal: str = ""
    to_verify: str = ""
    signal_deleted: bool = False  # 客户信号已删除，客群编号和名称仍用于分级、分配


class Action(SQLModel, table=True):
    id: str = Field(primary_key=True)  # R1
    segment_id: str = Field(foreign_key="segment.id")
    name: str
    category: ActionCategory
    unit_cost_wan: float
    unit_person_days: float
    count_cap: Optional[int] = None
    # 适用对象（总部 / 门店）和前置动作只写在客户分级关卡里（data/qualification/rules.yaml），不在基础数据里维护
    enabled: bool = True


class Customer(SQLModel, table=True):
    """一家客户。客群、城市、名称、排除按客户统一；最近接触到备注各列取最近一次拜访（CustomerVisit）的那一行。"""

    id: str = Field(primary_key=True)  # C01
    segment_id: str = Field(foreign_key="segment.id")
    name: str = ""
    city: str = ""
    # 以下各列随最近一次拜访同步（services/visits.py），不在这里直接改
    last_contact: Optional[date] = None
    known_signal: str = ""  # 已知信号
    source: str = ""  # 证据来源
    status: str = ""  # 当前状态（最近一次拜访的）
    pending_item: str = ""  # 待核事项（只用最近一次拜访的派核实问题）
    note: str = ""  # 备注（自由填写）
    excluded: bool = False  # 人工排除，不参与排程


class CustomerVisit(SQLModel, table=True):
    """客户明细的一行：一次拜访，也就是一条纪要。同一客户可以有多行；保存后 AI 按这一行抽取证据。"""

    # 删除行后证据仍引用这个编号，后台任务也不能把旧结果写到新行。
    __table_args__ = {"sqlite_autoincrement": True}

    id: Optional[int] = Field(default=None, primary_key=True)  # 记录号
    customer_id: str = Field(index=True)
    last_contact: Optional[date] = None  # 最近接触：这次拜访的日期，抽出的证据按此记事实日期
    known_signal: str = ""  # 已知信号：纪要原文，证据只能引用这里的原话
    source: str = ""  # 证据来源：按 rules.yaml validation.source_channels 判一手口头 / 一手书面 / 转述
    status: str = ""  # 当前状态：只供对照，不当证据
    pending_item: str = ""  # 待核事项
    note: str = ""  # 备注
    extract_state: str = "none"  # none 还没抽取 / running 抽取中 / done 已抽取 / failed 抽取失败
    extract_error: str = ""
    extract_seq: int = 0  # 每次排队抽取加一；抽取结果只写回最新一次排队
    # 行动反馈：这次拜访是哪条行动的反馈（一访至多一条行动，一条行动可以有多次拜访）。空 = 普通拜访
    work_item_id: Optional[int] = Field(default=None, index=True)
    request_key: str = ""  # 反馈请求的幂等键：重试同一请求不重复写拜访
    # 演示用 AI 模拟反馈：服务端标记，手改、重抽都保留；清理按批次撤回
    is_simulated: bool = False
    sim_batch_id: Optional[int] = Field(default=None, index=True)
    sim_generator: str = ""  # ai 模型生成 / template 规则模板
    created_at: datetime = Field(default_factory=now)


class RawNote(SQLModel, table=True):
    """粘贴的原始纪要，便于回溯引用。"""

    id: Optional[int] = Field(default=None, primary_key=True)
    source_type: str = ""
    source_date: Optional[date] = None
    text: str
    created_at: datetime = Field(default_factory=now)


class Setting(SQLModel, table=True):
    key: str = Field(primary_key=True)
    value: Any = Field(sa_column=Column(JSON))
    updated_at: datetime = Field(default_factory=now)


class Scenario(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    name: str
    description: str = ""
    base_scenario_id: Optional[int] = None
    overrides: dict = Field(default_factory=dict, sa_column=Column(JSON))
    result: Optional[dict] = Field(default=None, sa_column=Column(JSON))
    explanation: str = ""
    created_by: str = "user"
    created_at: datetime = Field(default_factory=now)
    solved_at: Optional[datetime] = None


class VerificationTask(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    customer_id: str = Field(foreign_key="customer.id", index=True)
    evidence_id: Optional[int] = None
    question: str
    ask_role: str = ""
    owner: str = ""
    due_date: Optional[date] = None
    status: TaskStatus = TaskStatus.TODO
    result: str = ""
    origin: str = "manual"
    # 客户分级自动派出的任务
    key: str = ""
    team: str = ""
    priority: int = 0
    star: bool = False
    shared_to: str = ""
    action_id: str = ""
    touch_status: str = ""
    # 这条任务核实的维度，以及最近一次被规则派出时这些维度的等级。
    # 规则不再派这条任务时，只在缺口确实补上（维度等级比当时高，或客户整家不再派核实）才关闭，
    # 不因待核事项改写、时钟或重算顺序提前关闭。
    dims: Optional[list] = Field(default=None, sa_column=Column(JSON))
    basis: Optional[dict] = Field(default=None, sa_column=Column(JSON))
    created_at: datetime = Field(default_factory=now)


class WorkItem(SQLModel, table=True):
    """行动清单的一条。两类来源互斥：方案动作（kind=plan，生效方案下发，唯一键 分析×客户×动作）、
    核实任务（kind=verify，按原核实任务 ID 和派发轮次，唯一键 任务×轮次）。
    业务员在行动上反馈 = 新增一条拜访并关联这条行动（CustomerVisit.work_item_id）；有反馈即完成，不单独登记完成。
    资源账不看这里：方案生成即花掉，逾期、删反馈都不退资源（services/qualification.effective_spend）。"""

    __table_args__ = (UniqueConstraint("uniq", name="uq_workitem_uniq"), {"sqlite_autoincrement": True})

    id: Optional[int] = Field(default=None, primary_key=True)
    kind: str  # plan 方案动作 / verify 核实任务
    uniq: str  # plan:{分析}:{客户}:{动作} / verify:{任务}:{轮次}
    customer_id: str = Field(index=True)
    analysis_id: Optional[int] = Field(default=None, index=True)
    action_id: str = ""  # 方案动作的动作编号；核实任务为相关动作（可空）
    task_id: Optional[int] = Field(default=None, index=True)
    generation: int = 1  # 核实任务的派发轮次：取消后重开、反馈后仍缺证据再派跟进，都新建一轮
    purpose: str = ""  # 方案动作：这次要做到什么；核实任务：要问清楚什么
    target_dims: list = Field(default_factory=list, sa_column=Column(JSON))  # 这一步要推动的维度
    conditions: list = Field(default_factory=list, sa_column=Column(JSON))  # 执行前还要核实的条件
    owner: str = ""
    ask_role: str = ""
    start_date: Optional[date] = None  # 从哪天起可以反馈：方案为分析日期，核实为派出日
    due_date: Optional[date] = None  # 方案为时间窗末日，核实保留原期限
    inactive_reason: str = ""  # 空 = 有效；replaced 方案已被替换 / cancelled 核实已取消
    inactive_note: str = ""
    inactive_at: Optional[datetime] = None
    created_at: datetime = Field(default_factory=now)


class SimBatch(SQLModel, table=True):
    """一次模拟反馈（演示用）：逐条或按方案批量。生成在写锁外，写回前重新核对行动和批次；重置会删掉在途批次，防旧任务回写。"""

    id: Optional[int] = Field(default=None, primary_key=True)
    analysis_id: Optional[int] = None  # 按方案批量时的方案
    item_ids: list = Field(default_factory=list, sa_column=Column(JSON))  # 要生成的行动
    skipped: list = Field(default_factory=list, sa_column=Column(JSON))  # [{item_id, customer_id, reason}]
    state: str = "running"  # running 生成中 / done 已写入 / failed 失败 / cleared 已清理
    generator: str = ""  # ai / template
    written: int = 0
    visit_ids: list = Field(default_factory=list, sa_column=Column(JSON))
    error: str = ""
    created_at: datetime = Field(default_factory=now)
    finished_at: Optional[datetime] = None


class Review(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    name: str = "第 30 天复盘"
    outcomes: dict = Field(default_factory=dict, sa_column=Column(JSON))  # 旧口径的手工结果，已下线；新复盘记为空
    rule_results: list = Field(default_factory=list, sa_column=Column(JSON))
    base_scenario_id: Optional[int] = None
    next_scenario_id: Optional[int] = None
    ai_report: str = ""
    created_at: datetime = Field(default_factory=now)


class LlmCallLog(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    task: str
    model: str
    input_tokens: Optional[int] = None
    output_tokens: Optional[int] = None
    latency_ms: int = 0
    valid: bool = True
    repaired: bool = False
    error: str = ""
    created_at: datetime = Field(default_factory=now)


class VersionStatus(str, Enum):
    DRAFT = "DRAFT"  # 草案，可删除、可重算
    APPROVED = "APPROVED"  # 已审批发布，快照不可变


class PlanVersion(SQLModel, table=True):
    """方案版本：发布后保存不可变快照（输入、评分配置、求解结果、审批理由、父版本）。"""

    id: Optional[int] = Field(default=None, primary_key=True)
    name: str
    status: VersionStatus = VersionStatus.DRAFT
    parent_id: Optional[int] = None
    scenario_id: Optional[int] = None
    overrides: dict = Field(default_factory=dict, sa_column=Column(JSON))
    inputs: dict = Field(default_factory=dict, sa_column=Column(JSON))  # 求解输入快照
    inputs_hash: str = ""
    allocation: dict = Field(default_factory=dict, sa_column=Column(JSON))  # 分配 / 评分配置快照
    scoring: dict = Field(default_factory=dict, sa_column=Column(JSON))  # 旧口径的机会分规则快照，已下线，新版本记为空
    qualification: dict = Field(default_factory=dict, sa_column=Column(JSON))
    result: dict = Field(default_factory=dict, sa_column=Column(JSON))
    events: list = Field(default_factory=list, sa_column=Column(JSON))  # 触发重算的信号变化
    change_note: str = ""
    conflicts: list = Field(default_factory=list, sa_column=Column(JSON))
    approval_reason: str = ""
    approved_by: str = ""
    approved_at: Optional[datetime] = None
    created_by: str = "user"
    created_at: datetime = Field(default_factory=now)


class LedgerState(str, Enum):
    RESERVED = "RESERVED"  # 预留：重算时可释放、可重排
    LOCKED = "LOCKED"  # 锁定承诺：重算时先扣除，解锁需审批并计解约费
    ACTUAL = "ACTUAL"  # 实际发生：重算时先扣除
    RELEASED = "RELEASED"  # 已释放


class LedgerEntry(SQLModel, table=True):
    """资源账：按分配记录（动作 × 客户 × 阶段）登记预留、锁定和实际发生。"""

    id: Optional[int] = Field(default=None, primary_key=True)
    version_id: int = Field(index=True)  # 当前归属的已批准版本
    origin_version_id: int  # 首次登记的版本
    action_id: str
    customer_id: str
    period: str
    state: LedgerState = LedgerState.RESERVED
    planned: dict = Field(default_factory=dict, sa_column=Column(JSON))  # 计划用量
    actual: dict = Field(default_factory=dict, sa_column=Column(JSON))  # 实际用量（ACTUAL 时）
    fee: dict = Field(default_factory=dict, sa_column=Column(JSON))  # 解约费（解锁后仍计入）
    released_by: Optional[int] = None
    note: str = ""
    # 客户分级时钟：预留最长 7 天；锁定需双方确认的日期
    reserved_at: Optional[date] = None
    reserved_until: Optional[date] = None
    agreed_date: Optional[date] = None
    completed_date: Optional[date] = None
    basis: list = Field(default_factory=list, sa_column=Column(JSON))  # 预留依据的证据 ID
    release_code: str = ""  # EXPIRED / WITHDRAWN / CANCELLED / RECALC
    updated_at: datetime = Field(default_factory=now)


# ---------- 客户分级（docs/customer-qualification-rules.md） ----------


class QualEvidenceStatus(str, Enum):
    ACTIVE = "ACTIVE"  # 通过自动校验即生效
    WITHDRAWN = "WITHDRAWN"  # 被驳回、更正或撤回（留档）
    SUPERSEDED = "SUPERSEDED"  # 被新版本替换（留档）


class QualEvidence(SQLModel, table=True):
    """维度证据：校验、双抽合并后的结果。按版本留档，重算可追溯。"""

    id: Optional[int] = Field(default=None, primary_key=True)
    customer_id: str = Field(index=True)
    dimension: str  # N/K/M/P/A/B/D/C，或事实名、defer
    kind: str = "dim"  # dim / fact / defer
    scope_key: str = ""  # M：动作；B：项目|预算周期
    value: int = 0
    action_label: str = ""  # M 的动作说法
    tags: dict = Field(default_factory=dict, sa_column=Column(JSON))
    quote: str = ""
    speaker: str = ""
    speaker_role: str = ""
    fact_date: Optional[date] = None
    polarity: str = "affirm"
    missing: list = Field(default_factory=list, sa_column=Column(JSON))
    source_grade: str = ""  # 一手书面 / 一手口头 / 二手
    source_type: str = ""
    valid_until: Optional[date] = None
    agreed_date: Optional[date] = None
    authority: int = 0
    covers: list = Field(default_factory=list, sa_column=Column(JSON))
    corrects: bool = False
    runs: list = Field(default_factory=list, sa_column=Column(JSON))  # 两次抽取的原始取值
    checks: list = Field(default_factory=list, sa_column=Column(JSON))  # 校验记录
    extraction: dict = Field(default_factory=dict, sa_column=Column(JSON))
    status: QualEvidenceStatus = QualEvidenceStatus.ACTIVE
    version: int = 1
    parent_id: Optional[int] = None
    note_ref: str = ""  # 纪要编号
    visit_id: Optional[int] = Field(default=None, index=True)  # 抽自客户明细的哪一行
    raw_text_id: Optional[int] = None
    origin: str = "fixture"  # fixture / llm / manual
    rules_version: str = ""
    status_note: str = ""
    created_at: datetime = Field(default_factory=now)


class QualRun(SQLModel, table=True):
    """一次重算：规则版本、证据集合与结果快照。"""

    id: Optional[int] = Field(default=None, primary_key=True)
    as_of: date
    rules_version: str = ""
    trigger: str = ""
    evidence_ids: list = Field(default_factory=list, sa_column=Column(JSON))
    snapshot: dict = Field(default_factory=dict, sa_column=Column(JSON))
    created_at: datetime = Field(default_factory=now)


class QualChange(SQLModel, table=True):
    """维度取值变化（自动降级 / 升级），驾驶舱统计本周自动降级与被阻断的资源。"""

    id: Optional[int] = Field(default=None, primary_key=True)
    run_id: Optional[int] = None
    customer_id: str = Field(index=True)
    dimension: str
    scope_key: str = ""
    old_value: int = 0
    new_value: int = 0
    direction: str = "down"  # down / up
    reason: str = ""
    on_date: date
    blocked: dict = Field(default_factory=dict, sa_column=Column(JSON))  # 因此被阻断的资源用量
    blocked_actions: list = Field(default_factory=list, sa_column=Column(JSON))


class ContactLog(SQLModel, table=True):
    """触达日志：区分“已问未答”（no_answer）与“已答复”（answered）；没有日志即“没去问”。"""

    id: Optional[int] = Field(default=None, primary_key=True)
    customer_id: str = Field(index=True)
    on_date: date
    channel: str = ""
    person: str = ""
    outcome: str = "no_answer"  # no_answer / answered
    task_id: Optional[int] = None
    note: str = ""


class QualArchive(SQLModel, table=True):
    customer_id: str = Field(primary_key=True)
    since: date


# ---------- 客群权重 ----------


class SegmentWeight(SQLModel, table=True):
    """客群权重：排方案时客户得分 = 八个维度相加 × 所在客群的权重。没有这一行的客群按 1.0。"""

    segment_id: str = Field(primary_key=True)
    weight: float = 1.0
    updated_at: datetime = Field(default_factory=now)


class SegmentWeightLog(SQLModel, table=True):
    """客群权重的每次保存：改了哪些客群、从多少到多少，以及保存前后的整套权重（用于恢复上一版）。"""

    id: Optional[int] = Field(default=None, primary_key=True)
    changes: list = Field(default_factory=list, sa_column=Column(JSON))  # [{segment_id, name, old, new}]
    before: dict = Field(default_factory=dict, sa_column=Column(JSON))
    after: dict = Field(default_factory=dict, sa_column=Column(JSON))
    note: str = ""  # 保存 / 恢复上一版
    created_at: datetime = Field(default_factory=now)


# ---------- 方案分析 ----------


class PlanAnalysis(SQLModel, table=True):
    """一次方案分析：按分析日期取只读截面、按目标求解。存档后不可修改，打开看的是快照，不随当前数据重算。
    有方案的分析生成即生效，计入已投入（资源账只记生效方案投了哪些动作、花多少）；没有审批。
    同一分析日期重新分析时，新方案替换旧方案，旧方案标「已替换」、不计投入，记录仍可查。
    空方案不能生效，只存诊断记录。"""

    id: Optional[int] = Field(default=None, primary_key=True)
    as_of: date  # 分析日期
    goal: str  # screen 筛选意向 / advance 推进商机 / close 促成成交
    resources: dict = Field(default_factory=dict, sa_column=Column(JSON))  # 本阶段资源：天数、预算、人天、活动、深度
    window_start: date
    window_end: date
    snapshot: dict = Field(default_factory=dict, sa_column=Column(JSON))  # 截面、客户八维与得分、关卡结果、未选原因、权重
    solve_input: dict = Field(default_factory=dict, sa_column=Column(JSON))  # 求解输入，重放用
    result: dict = Field(default_factory=dict, sa_column=Column(JSON))
    input_hash: str = ""
    result_hash: str = ""
    rules_version: str = ""
    rules_digest: str = ""
    previous_id: Optional[int] = None  # 上一次生效方案（分析日期更早的最近一条，对比用）
    explanation: str = ""
    explanation_source: str = ""  # ai / rule（AI 没连上或没通过数字核对时的确定性说明）
    explanation_model: str = ""
    explanation_checks: list = Field(default_factory=list, sa_column=Column(JSON))
    status: str = "effective"  # effective 生效 / replaced 已替换 / diagnostic 诊断记录（空方案）/ trial 试算（时间窗和生效方案重叠）
    replaced_by: Optional[int] = None
    replaced_at: Optional[datetime] = None
    replaces_id: Optional[int] = None  # 替换了哪一条（同一分析日期）
    created_at: datetime = Field(default_factory=now)
