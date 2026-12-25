"""客户分级证据、规则版本、核实任务与资源时钟。"""

from __future__ import annotations

import hashlib
import re
import json
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field, replace
from datetime import date, datetime, timedelta
from functools import lru_cache
from zoneinfo import ZoneInfo

import yaml
from fastapi.encoders import jsonable_encoder
from sqlmodel import Session, or_, select

from ..config import BACKEND_ROOT
from ..models import (
    Action, ContactLog, Customer, CustomerVisit, LedgerEntry, LedgerState, PhaseLimit,
    PlanVersion, QualArchive, QualChange, QualEvidence, QualEvidenceStatus, QualRun, Scenario,
    Setting, TaskStatus, VerificationTask, VersionStatus, now,
)
from ..rules.qualification import (
    RESOURCE_UNITS, Claim, Ctx, Decider, Engine, Judged, Note, QualConfig, State, capacity, display_check, load_config,
    parse_cond,
)

DATA = BACKEND_ROOT / "data" / "qualification"
CLOCK = "qualification_clock"


@lru_cache(maxsize=8)
def _parse_config(raw: str):
    return load_config(raw)


def rules():
    return _parse_config((DATA / "rules.yaml").read_text(encoding="utf-8"))


_OP_TEXT = {">=": "到 {v} 级", ">": "高于 {v} 级", "==": "等于 {v} 级", "!=": "不等于 {v} 级", "<=": "不高于 {v} 级", "<": "低于 {v} 级"}


def stage_steps(cfg: QualConfig) -> list[dict]:
    """阶段节点：按 rules.yaml 的 stages 从低到高排，每个阶段附一句大白话，说明从上一阶段往前一步还要满足什么。
    文字只由条件生成，改了 stages 跟着变；页面不显示阶段代号和维度代号。"""
    dims, facts = cfg.dims, set(cfg.facts)
    out, prev_conds = [], None
    for s in reversed(cfg.stages):
        need = ""
        if "any_positive" in s:
            keys = list(s["any_positive"])
            rest = [dims[d].name for d in dims if d not in keys]
            count = "一二三四五六七八九十"[len(dims) - 1] if 0 < len(dims) <= 10 else str(len(dims))
            need = f"{count}个方面里任一项有正面证据"
            if rest:
                need += f"（{'、'.join(rest)}除外）"
            prev_conds = None
        elif "all" in s:
            conds = [parse_cond(x, set(dims), facts) for x in s["all"]]
            old = {c.raw for c in prev_conds or []}
            new = [c for c in conds if c.raw not in old]
            parts, plain = [], []

            def flush():
                if plain:
                    names = "、".join(dims[c.name].name for c in plain)
                    both = "都" if len(plain) > 1 else ""
                    parts.append(f"{names}{both}{_OP_TEXT.get(plain[0].op, '').format(v=plain[0].value)}")
                    plain.clear()

            for c in new:
                spec = dims.get(c.name)
                if spec is None or c.kind != "dim":
                    flush()
                    parts.append(c.raw)
                    continue
                level = _OP_TEXT.get(c.op, "").format(v=c.value)
                if spec.scope == "action":
                    flush()
                    shorts = [cfg.actions[a].short or cfg.actions[a].name for a in s.get("m_actions", []) if a in cfg.actions]
                    head = f"{'或'.join(shorts)}的" if shorts else ""
                    tail = f"（{spec.label(c.value)}）" if c.op == ">=" else ""
                    parts.append(f"{head}{spec.name}{level}{tail}")
                elif plain and (plain[0].op, plain[0].value) != (c.op, c.value):
                    flush()
                    plain.append(c)
                else:
                    plain.append(c)
            flush()
            need = ("再加" if prev_conds else "") + "，".join(parts)
            prev_conds = conds
        out.append({"name": s["name"], "need": need})
    return out


def day_text(d: date) -> str:
    return f"{d.month} 月 {d.day} 日"


def superseded_map(a: "Assessment") -> dict[int, Judged]:
    """被后来同等或更高权限的说法取代的证据：{证据编号: 取代它的证据}。只在判定时计算，台账记录本身不改。"""
    out = {}
    for st in a.states.values():
        for old, by in st.superseded:
            if old.row_id is not None:
                out[old.row_id] = by
    return out


def superseded_notes(st: State, cfg: QualConfig) -> list[str]:
    notes = []
    for old, by in st.superseded:
        scope = cfg.scope_label(old.dim, old.key)
        label = cfg.dims[old.dim].label(old.value) if old.dim in cfg.dims else str(old.value)
        name = cfg.dims[old.dim].name if old.dim in cfg.dims else old.dim

        def said(j: Judged) -> str:
            who = j.role or j.speaker or "原文未写明说话人"
            return f"{day_text(j.fact_date)}{who}说的「{j.quote}」" if j.quote else f"{day_text(j.fact_date)}{who}的说法"

        notes.append(f"{name}（{old.dim}{f' · {scope}' if scope else ''}）：{said(old)}（{label}）"
                     f"已被 {said(by)}取代")
    return notes


def evidence_view(row: QualEvidence, cfg: QualConfig, superseded: dict | None = None) -> dict:
    scope = ""
    if row.kind == "fact":
        label = cfg.facts.get(row.dimension, {}).get("name", "客户侧事实")
        label += " · " + {-1: "否", 0: "未知", 1: "是"}.get(row.value, "未知")
    elif row.kind == "defer":
        label = "暂缓" if row.value else "暂缓待核实"
    else:
        spec = cfg.dims.get(row.dimension)
        label = f"{spec.name} · {spec.label(row.value)}" if spec else "分级待核实"
        scope = cfg.scope_label(row.dimension, row.scope_key)
    by = (superseded or {}).get(row.id) if row.status == QualEvidenceStatus.ACTIVE else None
    extra = {"status": QualEvidenceStatus.SUPERSEDED.value, "superseded_by": by.row_id,
             "status_note": f"已被 {day_text(by.fact_date)}{by.role or by.speaker or '原文未写明说话人'}的说法"
                            + (f"「{by.quote}」" if by.quote else "") + "取代，以后来的为准"
                            + (f"（证据 #{by.row_id}）" if by.row_id else "")} if by else {}
    return {**row.model_dump(mode="json"), **extra, "level_label": label, "scope_label": scope,
            "checks": [display_check(check) for check in (row.checks or [])]}


def enabled(session: Session) -> bool:
    return session.get(Setting, CLOCK) is not None


def business_today() -> date:
    """业务日按配置的业务时区（settings.timezone，目前为 Asia/Shanghai）计算，不随服务器时区变化。"""
    return datetime.now(ZoneInfo(rules().setting("timezone"))).date()


def clock(session: Session) -> date:
    row = session.get(Setting, CLOCK)
    replay = row.value.get("as_of") if row else None
    return date.fromisoformat(replay) if replay else business_today()


def needs_tick(session: Session) -> bool:
    """真实时钟模式下，业务日变化后还没有推进过。回放模式只由“推进回放日期”推进。"""
    row = session.get(Setting, CLOCK)
    if row is None or row.value.get("as_of"):
        return False
    last = session.exec(select(QualRun.as_of).order_by(QualRun.id.desc())).first()
    return last != clock(session)


def tick(session: Session, trigger: str) -> "Assessment":
    """显式推进时钟：释放到期预留、无回应落档、同步核实任务，并留一次重算记录。"""
    a = recompute(session, trigger)
    session.commit()
    return a


def review_day(session: Session) -> date:
    row = session.get(Setting, CLOCK)
    start = date.fromisoformat(row.value["start"]) if row and row.value.get("start") else clock(session)
    return start + timedelta(days=rules().setting("cohort_review_days", 30))


def catalog(session: Session) -> dict:
    """动作目录：客群、次数上限、单次成本、是否启用。适用于哪些客户只看客群，总部 / 门店由关卡的 org: 条件判断。"""
    rows = {
        a.id: {"segment_id": a.segment_id, "unit_cost": a.unit_cost_wan, "cap": a.count_cap, "enabled": a.enabled}
        for a in session.exec(select(Action)).all()
    }
    return rows


def engine(session: Session) -> Engine:
    return Engine(rules(), {aid: row for aid, row in catalog(session).items() if row["enabled"]})


# 校验代码的版本：校验逻辑改了（不只是 rules.yaml）时加一，已存证据会按新校验重判（见 refresh_judgements）。
# 2：「已完成」要素只看原文（过去时 + 完成词），不再要求模型另填 done 标记。
# 3：肯定类要素（客户明确同意等）的引文里有被否定的肯定词（不同意、未确认）时不算。
# 4：漏填时态时校验动作和明确完成词的连续原文。
VALIDATOR_VERSION = 4


def rules_digest(eng: Engine) -> str:
    return hashlib.sha256((eng.cfg.model_dump_json() + f"|validator:{VALIDATOR_VERSION}").encode()).hexdigest()


def _rejudge(eng: Engine, row: QualEvidence, segment_id: str) -> dict:
    src = row.extraction
    note = Note(row.note_ref, row.customer_id, row.source_type, date.fromisoformat(src["note_date"]),
                src["text"], channel=src["channel"], reported=src["reported"], segment_id=segment_id)
    if row.origin == "manual":
        results = eng.judge_note(note, [[Claim.from_dict(src["manual"])]], manual=True)
    else:
        results = eng.judge_note(note, [[Claim.from_dict(cl) for cl in run] for run in src["runs"]])
    return {(j.kind, j.dim, j.key): j for j in results}


def refresh_judgements(session: Session) -> int:
    """规则或校验代码变了以后，把已存证据按原始双抽结果或单条人工判定重新校验并写回：
    等级、校验记录、缺失要素、有效期等随之更新，证据台账和判定一致。不重新调用模型。返回改动的条数。"""
    eng = engine(session)
    digest = rules_digest(eng)
    rows = [r for r in session.exec(select(QualEvidence).where(QualEvidence.status == QualEvidenceStatus.ACTIVE)).all()
            if (r.extraction or {}).get("text") and (r.extraction or {}).get("rules_digest") != digest]
    cache: dict = {}
    changed = 0
    for row in rows:
        src = row.extraction
        c = session.get(Customer, row.customer_id)
        if c is None:
            continue
        key = (row.customer_id, row.note_ref)
        if key not in cache:
            cache[key] = _rejudge(eng, row, c.segment_id)
        j = cache[key].get((row.kind, row.dimension, row.scope_key))
        if j is not None and (row.value, row.checks or [], row.missing or [], row.valid_until, row.agreed_date,
                              row.source_grade, row.authority) != (
                j.value, j.checks, j.missing, j.valid_until, j.agreed_date, j.grade, j.authority):
            row.value, row.checks, row.missing = j.value, j.checks, j.missing
            row.valid_until, row.agreed_date, row.source_grade, row.authority = (
                j.valid_until, j.agreed_date, j.grade, j.authority)
            changed += 1
        row.extraction = {**src, "rules_digest": digest}
        session.add(row)
    if rows:
        session.commit()
    return changed


def live_ledger(session: Session) -> list[LedgerEntry]:
    """资源账已简化为「方案生效即计入投入」（effective_spend）：不再有预留 / 锁定 / 到期释放 / 解约费。
    旧库里的资源账记录只读留档，不再参与判定。"""
    return []


def effective_spend(session: Session, day: date | None = None, *, before: bool = False) -> list[dict]:
    """资源账：每份生效方案投了哪些动作、花多少（生成即生效、计入投入；已替换的不计）。day 给出时只算分析日期不晚于 day 的；
    before=True 时只算分析日期早于 day 的（方案分析用：同一天的生效方案会被这次分析替换，不计入）。"""
    from ..models import PlanAnalysis

    q = select(PlanAnalysis).where(PlanAnalysis.status == "effective")
    if day is not None:
        q = q.where(PlanAnalysis.as_of < day if before else PlanAnalysis.as_of <= day)
    out = []
    for row in session.exec(q.order_by(PlanAnalysis.id)).all():
        for it in (row.result or {}).get("items", []):
            out.append({"analysis_id": row.id, "as_of": row.as_of, "window_start": row.window_start,
                        "window_end": row.window_end, "action_id": it["action_id"], "customer_id": it["customer_id"],
                        "cost_wan": float(it.get("unit_cost_wan", 0)), "person_days": float(it.get("unit_person_days", 0)),
                        "use": it.get("use", {})})
    return out


def write_note(session: Session, eng: Engine, note: Note, runs: list[list[Claim]], *,
               origin: str, raw_id: int | None = None, visit_id: int | None = None,
               parents: dict | None = None) -> list[QualEvidence]:
    """写入校验、合并后的证据，按类型、维度、范围关联作废的上一版。"""
    rows = []
    manual = origin == "manual"
    results = eng.judge_note(note, runs, manual=manual)
    if manual:
        if len(runs[0]) != 1:
            raise ValueError("一次只修订一条证据")
        claim = runs[0][0]
        if not results or results[0].value != claim.value:
            problem = "，".join(results[0].checks[:-1]) if results else "没有有效判定"
            raise ValueError(f"{eng.dims[claim.dim].name}无法按 {claim.value} 级保存，{problem}。未保存任何改动")
        payload = {"manual": asdict(claim)}
    else:
        payload = {"runs": [[asdict(cl) for cl in run] for run in runs]}
    source = jsonable_encoder({"note_date": note.date, "text": note.text, "channel": note.channel,
                               "reported": note.reported, "rules_digest": rules_digest(eng), **payload})
    for result in results:
        previous = (parents or {}).get((result.kind, result.dim, result.key))
        row = QualEvidence(
            customer_id=result.customer_id, dimension=result.dim, kind=result.kind, scope_key=result.key,
            value=result.value, action_label=result.action or "", tags=jsonable_encoder(result.tags),
            quote=result.quote, speaker=result.speaker, speaker_role=result.role, fact_date=result.fact_date,
            polarity=result.polarity, missing=result.missing, source_type=note.source, source_grade=result.grade,
            valid_until=result.valid_until, agreed_date=result.agreed_date, authority=result.authority,
            covers=result.covers, corrects=result.corrects, runs=result.runs, checks=result.checks,
            note_ref=note.id, raw_text_id=raw_id, visit_id=visit_id, origin=origin, rules_version=eng.cfg.version,
            version=(previous.version + 1) if previous else 1, parent_id=previous.id if previous else None,
            extraction=source,
        )
        session.add(row)
        rows.append(row)
    session.flush()
    return rows


def as_judged(eng: Engine, row: QualEvidence) -> Judged:
    return Judged(
        row.note_ref, row.customer_id, row.dimension, row.scope_key, row.value, row.runs or [], row.checks or [],
        row.source_grade, row.fact_date or date.min, row.valid_until, row.authority, quote=row.quote,
        speaker=row.speaker, role=row.speaker_role, polarity=row.polarity, missing=row.missing or [],
        tags=row.tags or {}, action=row.action_label, catalog_action=row.scope_key if row.scope_key in eng.cfg.actions else None,
        covers=row.covers or [], corrects=row.corrects, kind=row.kind, origin=row.origin,
        until=row.valid_until if row.kind == "defer" else None, agreed_date=row.agreed_date, row_id=row.id,
    )


@dataclass
class Assessment:
    eng: Engine
    decider: Decider
    ctx: Ctx
    evidence: list[QualEvidence]
    ledger: list[LedgerEntry]
    decisions: dict
    tasks: list[dict]
    cohorts: dict
    commitments: dict = field(default_factory=dict)  # 解锁审批人和解约费，读 rules.yaml 的 commitments
    cutoff: dict = field(default_factory=dict)  # 截面：用到哪些拜访、哪些客户没有合格拜访、数据提示

    @property
    def states(self) -> dict[str, State]:
        return self.ctx.states


def visit_cutoff(session: Session, day: date) -> dict:
    """按日期 D 取客户明细的截面：只用最近接触 ≤ D 的拜访。待核事项、当前状态取截面内最近一次拜访；
    D 之后的拜访（哪怕引文里写了更早的日期）一律不用。只读。"""
    customers = {c.id: c for c in session.exec(select(Customer)).all()}
    used: dict[str, list[CustomerVisit]] = defaultdict(list)
    undated, pending, failed, later = [], [], [], 0
    for v in session.exec(select(CustomerVisit).order_by(CustomerVisit.customer_id, CustomerVisit.id)).all():
        if v.customer_id not in customers:
            continue
        if v.last_contact is None:
            undated.append(v)
            continue
        if v.last_contact > day:
            later += 1
            continue
        used[v.customer_id].append(v)
        if v.extract_state in ("running", "none"):
            pending.append(v)
        elif v.extract_state == "failed":
            failed.append(v)
    latest = {cid: max(rows, key=lambda v: (v.last_contact, v.id or 0)) for cid, rows in used.items()}
    notes = []
    if undated:
        notes.append(f"{len(undated)} 条拜访没填最近接触日期，没有用上（"
                     + "、".join(sorted({v.customer_id for v in undated})) + "）")
    if pending:
        notes.append(f"{len(pending)} 条拜访还在抽取或还没抽取，它们的证据这次没算上（"
                     + "、".join(sorted({v.customer_id for v in pending})) + "）")
    if failed:
        notes.append(f"{len(failed)} 条拜访抽取失败，它们的证据这次没算上（"
                     + "、".join(sorted({v.customer_id for v in failed})) + "），可以在客户明细补抽")
    if later:
        notes.append(f"{later} 条拜访晚于 {day.isoformat()}，这次分析不用")
    return {
        "as_of": day.isoformat(),
        "visits": [{"id": v.id, "customer_id": v.customer_id, "last_contact": v.last_contact.isoformat(),
                    "extract_seq": v.extract_seq, "extract_state": v.extract_state}
                   for rows in used.values() for v in rows],
        "visit_ids": sorted(v.id for rows in used.values() for v in rows),
        "latest": {cid: {"visit_id": v.id, "last_contact": v.last_contact.isoformat(), "status": v.status,
                         "pending_item": v.pending_item} for cid, v in sorted(latest.items())},
        "without_visit": sorted(cid for cid in customers if cid not in used),
        "later_visits": later,
        "notes": notes,
    }


def assess(session: Session, as_of: date | None = None, *, snapshot: bool = False) -> Assessment:
    """按日期 D 判定。证据只用最近接触 ≤ D 的拜访抽出的、事实日期 ≤ D 的；有效期、补录期、冲突裁决、组织继承都按 D 算。
    snapshot=True（方案分析）：只列截至 D 有合格拜访的客户，没有的单列在 cutoff["without_visit"]。只读，不写库。"""
    day = as_of or clock(session)
    eng = engine(session)
    decider = Decider(eng)
    cut = visit_cutoff(session, day)
    used_visits = set(cut["visit_ids"])
    customers = {}
    for c in session.exec(select(Customer)).all():
        if snapshot and c.id not in cut["latest"]:
            continue
        row = c.model_dump()
        row["pending_item"] = cut["latest"].get(c.id, {}).get("pending_item", "")
        row["status"] = cut["latest"].get(c.id, {}).get("status", "")
        customers[c.id] = row
    rows = [r for r in session.exec(select(QualEvidence).where(
        QualEvidence.status == QualEvidenceStatus.ACTIVE, QualEvidence.fact_date <= day,
    ).order_by(QualEvidence.id)).all() if r.visit_id is None or r.visit_id in used_visits]
    digest = rules_digest(eng)
    judged = []
    revised = {}
    for row in rows:
        source = row.extraction or {}
        if source.get("text") and source.get("rules_digest") != digest and row.customer_id in customers:
            cache_key = (row.customer_id, row.note_ref)
            if cache_key not in revised:
                revised[cache_key] = _rejudge(eng, row, customers[row.customer_id]["segment_id"])
            effective = revised[cache_key].get((row.kind, row.dimension, row.scope_key))
            if effective:
                judged.append(replace(effective, row_id=row.id))
        elif row.kind != "dim" or row.dimension in eng.dims:
            judged.append(as_judged(eng, row))
    states = eng.build_states(customers, judged, day)
    logs = defaultdict(list)
    for row in session.exec(select(ContactLog).where(ContactLog.on_date <= day).order_by(ContactLog.id)).all():
        logs[row.customer_id].append({"date": row.on_date, "person": row.person, "channel": row.channel,
                                      "outcome": row.outcome, "task_id": row.task_id, "note": row.note})
    ledger = live_ledger(session)
    # 方案分析（snapshot）只算分析日期之前生效的方案：同一天的生效方案会被这次分析替换，不参与复盘和「已排定」
    spend = effective_spend(session, day, before=snapshot)
    ctx = Ctx(day, states=states, contacts=dict(logs))
    # 前置（done:R3、chain_done:R5）只认截至 D 已关联的方案动作反馈：行动清单上这个动作有一条拜访、拜访在截面内。
    # 核实反馈不解锁；方案生效本身不算完成；「已反馈」不推断采购意向或授权（那些仍看原话抽取）。
    ctx.done = linked_done(session, set(cut["visit_ids"]))
    # 原话写明已完成（这个动作的下一步承诺 M=3，如「演示已举办」）：单列为历史已做，只用来防重排，不解锁前置
    m3 = {(aid, cid) for cid, st in states.items() for aid, v in st.m.items() if v >= 3 and aid in eng.cfg.actions}
    # 生效方案里时间窗还没结束的动作（要去执行）和已做过的动作：不再算「可预留」，客群规则按「已排定」计
    ctx.approved = {(x["action_id"], x["customer_id"]) for x in spend if x["window_end"] >= day}
    ctx.committed = ctx.approved | ctx.done | m3
    cut["history_done"] = sorted(f"{aid}|{cid}" for aid, cid in m3 - ctx.done)
    cohorts = cohort_review(session, eng, decider, ctx, spend)
    if day >= review_day(session):
        ctx.paused_actions = {aid: value["name"] for value in cohorts.values() if value["paused"] for aid in value["covers"]}
    decisions = {cid: decider.decide(st, ctx) for cid, st in states.items()}
    archives = {a.customer_id: a for a in session.exec(select(QualArchive)).all()}
    for cid, d in decisions.items():
        if d.kind in ("合规阻断", "归档") and "无回应" not in d.label:
            continue
        archive = archives.get(cid)
        if archive and archive.since <= day and not any(
            x["outcome"] == "answered" and x["date"] >= archive.since for x in logs[cid]
        ):
            d.kind, d.label, d.reason = "归档", "归档：无回应达到规则", "只有新回应才重开"
            d.no_response["met"] = True
        if d.kind == "归档":
            d.tasks = []
            if archive and day >= archive.since + timedelta(days=eng.cfg.no_response["remind_after_days"]):
                d.tasks = [decider._task(states[cid], d, "contact_log", f"no_response_reminder:{archive.since}",
                                         "核实是否有新的客户回应", star=True)]
        if d.kind in ("归档", "合规阻断", "暂停", "转向"):
            d.reservable, d.lockable, d.reserve_action = [], [], None
    decider.shared_tasks(decisions, states)
    tasks = decider.prioritize(decisions, states, day)
    for t in tasks:
        t["touch_status"] = "not_asked"
    return Assessment(eng, decider, ctx, rows, ledger, decisions, tasks, cohorts, commitment_policy(), cut)


def linked_done(session: Session, visit_ids: set[int]) -> set[tuple[str, str]]:
    """截面内已关联反馈的方案动作：{(动作, 客户)}。拜访须在截面（visit_ids）内：有日期、不晚于 D、未删除。"""
    from ..models import WorkItem

    if not visit_ids:
        return set()
    rows = session.exec(select(WorkItem.action_id, WorkItem.customer_id, CustomerVisit.id)
                        .join(CustomerVisit, CustomerVisit.work_item_id == WorkItem.id)
                        .where(WorkItem.kind == "plan")).all()
    return {(aid, cid) for aid, cid, vid in rows if vid in visit_ids}


def cohort_review(session: Session, eng: Engine, decider: Decider, ctx: Ctx, spend: list[dict]) -> dict:
    """客群第 30 天规则（rules.yaml cohorts，规则不改）：达标 / 期初、完成、失访、阻断、是否暂停或加码。
    花费按生效方案计（生成即计入投入），完成按客户明细里的完成记录（M=3）计。"""
    out = {}
    budget = session.get(PhaseLimit, "ALL")
    spent = sum(x["cost_wan"] for x in spend)
    alloc = eng.cfg.allocation
    cap = capacity([{"id": aid, **meta, "verify_action": eng.cfg.actions[aid].verify_action}
                    for aid, meta in eng.catalog.items() if aid in eng.cfg.actions],
                   Counter(x["action_id"] for x in spend),
                   budget.budget_wan if budget and budget.budget_wan else 0, spent,
                   alloc["concentration_ratio"], alloc["quota_additions"])
    gates = decider.gates
    for sid, rule in eng.cfg.cohorts.items():
        enrolled = [ctx.states.get(cid) or State(cid, sid) for cid in rule["enrolled"]]
        covered = rule["covers"]
        def matches(st, conditions, aid):
            return not gates.eval([gates._parse(c, set(eng.dims), set(eng.cfg.facts)) for c in conditions], st, aid, ctx)

        def first_hand(st, spec):
            return st.dim(spec["dim"]) == spec["eq"] and any(
                j.value == spec["eq"] and j.grade != "二手" for j in st.evidence.get(spec["dim"], [])
            )

        def blockers(st, spec):
            if "lock_blocked" in spec:
                aid = spec["lock_blocked"]
                if (aid, st.customer_id) in ctx.committed:
                    return False
                return bool(gates.lock(aid, st, ctx) or not st.m_agreed.get(aid))
            return first_hand(st, spec)

        suggest, lock, pause = rule["suggest_add"], rule["lock_add"], rule["pause"]
        candidates = []
        if "min_done" in suggest:
            done = suggest["min_done"]
            candidates = [st for st in enrolled if (done["action"], st.customer_id) in ctx.done]
            can_suggest = len(candidates) >= done["count"] and any(matches(st, suggest["all"], covered[-1]) for st in candidates)
            can_lock = can_suggest and any(matches(st, suggest["all"] + lock["all"], covered[-1])
                                           and not gates.lock(covered[-1], st, ctx) and st.m_agreed.get(covered[-1], date.min) > ctx.as_of
                                           for st in candidates)
            achieved = len(candidates)
        elif "min_count" in suggest:
            cfg = suggest["min_count"]
            candidates = [st for st in enrolled if any(
                matches(st, cfg.get("all", []), aid) and (st.dim(cfg["dim"], aid) >= cfg["gte"])
                and ((aid, st.customer_id) in ctx.committed or st.m_agreed.get(aid, date.min) > ctx.as_of)
                for aid in cfg["actions"]
            )]
            can_suggest = len(candidates) >= suggest["count"]
            can_lock = can_suggest and any(not gates.lock(aid, st, ctx) for st in candidates for aid in covered)
            achieved = len(candidates)
        else:
            hq = ctx.states.get(suggest["hq"]) or enrolled[0]
            authorized = {store for j in hq.evidence.get("A", []) if j.value >= 2 for store in j.covers}
            can_suggest = matches(hq, suggest["all"], covered[-1]) and bool(authorized)
            cfg = lock["stores_meeting_lock"]
            candidates = [st for store in authorized if (st := ctx.states.get(store)) and
                          not gates.reserve(cfg["action"], st, ctx) and not gates.lock(cfg["action"], st, ctx)
                          and st.m_agreed.get(cfg["action"], date.min) > ctx.as_of]
            can_lock = can_suggest and len(candidates) >= cfg["count"]
            achieved = int(can_suggest)
        blocked = [st.customer_id for st in enrolled if any(
            blockers(st, spec) for spec in pause.get("any_of", [pause])
        )]
        if pause["rule"] == "all_enrolled":
            paused = bool(enrolled) and any(all(blockers(st, spec) for st in enrolled) for spec in pause["any_of"])
        elif pause["rule"] == "ratio":
            paused = bool(enrolled) and len(blocked) / len(enrolled) >= pause["ratio"]
        else:
            paused = pause["hq"] in blocked
        actual = [x for x in spend if x["action_id"] in covered]
        cost = round(sum(x["cost_wan"] for x in actual), 2)
        days = round(sum(x["person_days"] for x in actual), 2)
        out[sid] = {
            "name": sid, "covers": covered, "enrolled": len(enrolled), "achieved": achieved,
            "achievement_rate": achieved / len(enrolled) if enrolled else None,
            "completed": sum(any((aid, st.customer_id) in ctx.done for aid in covered) for st in enrolled),
            "lost": sum(decider.no_response(st, ctx)["met"] for st in enrolled),
            "blocked": len(blocked), "paused": paused, "can_suggest": can_suggest, "can_lock": bool(can_lock and not paused),
            "actual_cost": cost, "actual_days": days, "cost_per_achieved": round(cost / achieved, 2) if achieved else None,
            "days_per_achieved": round(days / achieved, 2) if achieved else None,
            "additional_budget": cap["segment_cap"].get(sid, 0) if can_suggest and not paused else 0,
        }
    remaining = cap["allocable"]
    for sid, result in out.items():
        offers = []
        allowance = min(remaining, result["additional_budget"])
        for row in cap["rows"]:
            if row["segment_id"] != sid or row["id"] not in result["covers"]:
                continue
            unit = row["unit_cost"]
            count = min(row["left"], int((allowance + 1e-8) / unit)) if unit else row["left"]
            if count:
                total = round(count * unit, 2)
                offers.append({"action_id": row["id"], "count": count, "amount": total})
                allowance -= total
                remaining -= total
        result["additional_actions"] = offers
        result["additional_budget"] = round(sum(offer["amount"] for offer in offers), 2)
    return out


def reservation_basis(a: Assessment, aid: str, cid: str) -> list[dict]:
    st = a.states[cid]
    def references(conditions):
        for cond in conditions:
            if isinstance(cond, dict):
                yield cond["if"]
                yield from references(cond["then"])
            else:
                yield cond
    refs = list(references(a.decider.gates.parsed[aid]["reserve"]))
    dims = {ref.name for ref in refs if ref.kind != "done" and ref.kind != "chain_done"}
    return [{"id": r.id, "dimension": r.dimension, "key": r.scope_key, "value": r.value,
             "quote": r.quote, "grade": r.source_grade, "authority": r.authority,
             "agreed_date": r.agreed_date.isoformat() if r.agreed_date else None, "covers": r.covers}
            for r in a.evidence if r.dimension in dims and r.value
            and (r.customer_id == cid or cid in (r.covers or []))
            and (r.dimension != "M" or r.scope_key == aid)
            and (r.valid_until is None or r.valid_until > a.ctx.as_of)
            and (r.kind != "dim" or st.dim(r.dimension, aid) == r.value)]


def commitment_policy() -> dict:
    """解约规则只在 rules.yaml 的 commitments 一处维护（题目没给，是我们补的假设）；
    资源账手工解锁和建议解约都读这里。"""
    policy = rules().commitments
    return {"fee": {k: float(v) for k, v in policy.cancellation.items()},
            "units": {k: RESOURCE_UNITS[k] for k in policy.cancellation},
            "approvers": list(policy.unlock_approvers),
            "periods": list(policy.unlock_periods)}


def termination_proposals(a: Assessment) -> list[dict]:
    """建议解约：已锁定的动作，之后客户明确拒绝（这个动作的 M 为 -1）。

    只看 M：M 不再是 -1（后来同等或更高权限的人又同意，或拒绝的证据被撤回、更正）才自动撤回；
    拒绝之后触达日志里有新答复但 M 仍是 -1 的，建议保留。只在判定时计算，不写库，撤回后锁定照旧。
    随方案版本交解锁审批人（rules.yaml 的 commitments.unlock_approvers）审批，批准该版本时执行解约。
    """
    out = []
    fee, units = a.commitments.get("fee", {}), a.commitments.get("units", {})
    approvers = "/".join(a.commitments.get("approvers", [])) or "审批人"
    for e in a.ledger:
        st = a.states.get(e.customer_id)
        if e.state != LedgerState.LOCKED or st is None or st.dim("M", e.action_id) != -1:
            continue
        refusal = max((j for j in st.evidence.get("M", []) if j.key == e.action_id and j.value == -1),
                      key=lambda j: (j.fact_date, j.row_id or 0))
        action = a.eng.cfg.actions[e.action_id].short if e.action_id in a.eng.cfg.actions else e.action_id
        fee_text = "、".join(f"{v:g} {units.get(k) or k}" for k, v in fee.items()) or "无"
        out.append({
            "ledger_id": e.id, "customer_id": e.customer_id, "customer_name": st.name, "action_id": e.action_id,
            "action": action, "period": e.period, "agreed_date": e.agreed_date.isoformat() if e.agreed_date else None,
            "evidence_id": refusal.row_id, "quote": refusal.quote, "speaker_role": refusal.role or refusal.speaker,
            "refused_on": refusal.fact_date.isoformat(), "fee": fee, "fee_text": fee_text, "approvers": approvers,
            "text": f"建议解约：{e.customer_id} {st.name}的{action}（{e.action_id}）已锁定，"
                    f"客户 {day_text(refusal.fact_date)}明确拒绝（{refusal.role or refusal.speaker or '原文未写明说话人'}：“{refusal.quote}”"
                    + (f"，证据 #{refusal.row_id}" if refusal.row_id else "") + f"），解约费 {fee_text}",
        })
    return out


def has_new_basis(old: list, candidate: list) -> bool:
    def fact(row):
        return {k: v for k, v in row.items() if k not in ("id", "quote")}
    return any(not any(fact(r) == fact(before) for before in (old or [])) for r in candidate)


def released_reservations(session: Session) -> dict:
    day = clock(session)
    return {(entry.action_id, entry.customer_id): entry for entry in session.exec(
        select(LedgerEntry).where(LedgerEntry.reserved_at.is_not(None), or_(
            LedgerEntry.state == LedgerState.RELEASED,
            (LedgerEntry.state == LedgerState.RESERVED) & (LedgerEntry.reserved_until <= day),
        ))
        .order_by(LedgerEntry.id)
    ).all()}


def release_invalid(session: Session, a: Assessment) -> bool:
    changed = False
    active = {r.id for r in a.evidence}
    for e in a.ledger:
        if e.state != LedgerState.RESERVED or e.reserved_until is None:
            continue
        decision = a.decisions.get(e.customer_id)
        code = ""
        if e.reserved_until <= a.ctx.as_of:
            code = "EXPIRED"
        elif any(r["id"] not in active for r in (e.basis or [])):
            code = "WITHDRAWN"
        elif decision is None or e.action_id not in decision.reservable:
            code = "RECALC"
        if code:
            e.state, e.release_code, e.updated_at = LedgerState.RELEASED, code, now()
            session.add(e)
            changed = True
    if changed:
        session.flush()
    return changed


def task_key(row: dict) -> str:
    return hashlib.sha256(json.dumps([row["customer_id"], row["key"], row["question"]], ensure_ascii=False).encode()).hexdigest()


def attach_tasks(session: Session, a: Assessment) -> None:
    """只读：把已派出的任务编号、触达状态和期限并到本次判定的任务上，不写库。"""
    saved = {t.key: t for t in session.exec(select(VerificationTask).where(
        VerificationTask.origin == "qualification",
    )).all()}
    for row in a.tasks:
        task = saved.get(task_key(row)) if row["dispatch"] else None
        if task is None:
            continue
        observed = [x for x in a.ctx.contacts.get(task.customer_id, []) if x["task_id"] == task.id]
        row.update(id=task.id, touch_status=observed[-1]["outcome"] if observed else "not_asked",
                   due_date=min(task.due_date, row["due_date"]) if task.due_date else row["due_date"])


def _dim_values(a: Assessment, cid: str, dims: list) -> dict:
    st = a.states.get(cid)
    return {d: st.dim(d) for d in dims if st is not None and d in a.eng.dims}


_DIM_MARK = re.compile(r"[（(]([NKMPABDC])\d")


def guess_dims(cfg, question: str) -> list[str]:
    """老库里没记维度的任务：按问法里的维度标记（如「（K2）」）和待核事项词表推断核实的维度；推断不出返回空。"""
    dims = _DIM_MARK.findall(question or "")
    for dname, words in (cfg.pending_vocab or {}).items():
        if any(w in (question or "") for w in words):
            dims.append(dname)
    return list(dict.fromkeys(dims))


def backfill_task_dims(session: Session) -> int:
    """老库迁移：开着的核实任务补记维度和当时等级（按当前时钟的判定对上任务编号），可重复执行。
    必须在第一次重算前做，否则老任务没有维度，规则换了问法时无从判断缺口是否补上。"""
    todo = [t for t in session.exec(select(VerificationTask).where(
        VerificationTask.origin == "qualification",
        VerificationTask.status.in_([TaskStatus.TODO, TaskStatus.DOING]))).all() if not t.dims]
    if not todo or not enabled(session):
        return 0
    a = assess(session)
    rows = {task_key(r): r for r in a.tasks if r["dispatch"]}
    n = 0
    for t in todo:
        row = rows.get(t.key)
        dims = list(row["dims"]) if row else guess_dims(a.eng.cfg, t.question)
        if not dims:
            continue
        t.dims = dims
        t.basis = {"as_of": a.ctx.as_of.isoformat(), "dims": _dim_values(a, t.customer_id, dims)}
        session.add(t)
        n += 1
    session.commit()
    return n


def stops_asking(d) -> bool:
    """规则判定这家整家不再派核实（与 rules/qualification.py 的 tasks() 一致）：合规阻断，或归档且不是无回应。"""
    return d.kind == "合规阻断" or (d.kind == "归档" and "无回应" not in d.label)


def gap_filled(a: Assessment, task: VerificationTask) -> bool:
    """规则不再派这条任务时，缺口是否确实补上：
    - 判定日早于任务最近一次被派出的日子（回放时钟回拨）→ 判不了，保留；
    - 客户整家不再派核实（合规阻断、归档）→ 补上；
    - 这家现在还有派出的任务核实同一维度 → 没补上（只是换了问法）；
    - 这条任务核实的维度里有一项等级比派出时高（有了新证据）→ 补上；
    - 其余（只是待核事项改写了、截面里新拜访还没抽完）→ 没补上，任务保留。
    老库里没记维度的任务无从判断，按原口径关闭。"""
    cid = task.customer_id
    dims = list(task.dims or []) or guess_dims(a.eng.cfg, task.question)
    if not dims:
        return True
    basis = task.basis or {}
    since = basis.get("as_of")
    if since and a.ctx.as_of < date.fromisoformat(since):
        return False
    d = a.decisions.get(cid)
    if d is None:  # 截面里没有这家：判不了，保留
        return False
    if stops_asking(d):
        return True
    rows = [r for r in a.tasks if r["customer_id"] == cid and r["dispatch"]]
    if any(set(r["dims"]) & set(dims) for r in rows):
        return False
    then, now_v = basis.get("dims") or {}, _dim_values(a, cid, dims)
    return any(x in now_v and x in then and now_v[x] > then[x] for x in dims)


def sync_tasks(session: Session, a: Assessment):
    previous = {t.key: t for t in session.exec(select(VerificationTask).where(
        VerificationTask.origin == "qualification",
    )).all()}
    wanted = {task_key(row): row for row in a.tasks if row["dispatch"]}
    # 规则这次不再派、但还开着的任务：同一客户、同一维度换了问法（多因待核事项改写）的，沿用原任务，不关旧开新
    orphans = [t for k, t in previous.items() if k not in wanted and t.status in (TaskStatus.TODO, TaskStatus.DOING)
               and t.dims]
    rebound: dict[str, VerificationTask] = {}
    for key, row in wanted.items():
        if key in previous:
            continue
        match = next((t for t in sorted(orphans, key=lambda t: t.id)
                      if t.customer_id == row["customer_id"] and set(t.dims) & set(row["dims"])), None)
        if match is not None:
            orphans.remove(match)
            rebound[key] = match
    active = set()
    for row in a.tasks:
        if not row["dispatch"]:
            continue
        key = task_key(row)
        active.add(key)
        old = previous.get(key) or rebound.get(key)
        task = old or VerificationTask(customer_id=row["customer_id"], key=key, origin="qualification",
                                       question=row["question"], owner=row["team"])
        task.key, task.question = key, row["question"]
        task.ask_role, task.team = row["ask_role"], row["team"]
        task.priority, task.star = row["priority"], row["star"]
        task.action_id = row["action"] or ""
        task.dims = list(row["dims"])
        task.basis = {"as_of": a.ctx.as_of.isoformat(), "dims": _dim_values(a, row["customer_id"], row["dims"])}
        task.due_date = min(task.due_date, row["due_date"]) if task.due_date and old else row["due_date"]
        if task.status == TaskStatus.CANCELLED:
            task.status, task.due_date = TaskStatus.TODO, row["due_date"]
        observed = [x for x in a.ctx.contacts.get(task.customer_id, []) if task.id and x["task_id"] == task.id]
        task.touch_status = observed[-1]["outcome"] if observed else "not_asked"
        session.add(task)
        session.flush()
        row.update(id=task.id, touch_status=task.touch_status, due_date=task.due_date)
    for task in previous.values():
        if task.key in active or task.status not in (TaskStatus.TODO, TaskStatus.DOING):
            continue
        if gap_filled(a, task):  # 只在规则判定缺口补上时关闭
            task.status = TaskStatus.CANCELLED
            session.add(task)
    session.flush()
    # 核实任务同步到行动清单（按任务 ID 和轮次幂等）：新派、重开建新一轮，取消关闭未反馈的一轮
    from . import work_items

    due_days = a.eng.cfg.setting("task_due_days", 7)
    for task in session.exec(select(VerificationTask).where(VerificationTask.origin == "qualification")
                             .order_by(VerificationTask.id)).all():
        work_items.sync_verify(session, task, a.ctx.as_of, due_days)


def snapshot(a: Assessment) -> dict:
    out = {}
    terminations = defaultdict(list)
    for p in termination_proposals(a):
        terminations[p["customer_id"]].append(p)
    for cid, d in a.decisions.items():
        st = a.states[cid]
        dimensions = {dim: {"name": spec.name, "value": st.dim(dim), "label": spec.label(st.dim(dim)),
                            "tags": st.tags.get(dim, {})} for dim, spec in a.eng.dims.items()}
        planned = sorted(aid for aid, c in a.ctx.approved if c == cid)  # 生效方案里、执行期还没结束的动作
        done = sorted(aid for aid, c in a.ctx.done if c == cid)
        cfg = a.eng.cfg
        m_items = [{"key": key, "scope_label": cfg.scope_label("M", key) or st.m_label.get(key, key), "value": v,
                    "label": a.eng.dims["M"].label(v), "agreed_date": st.m_agreed.get(key),
                    "backfill_until": st.m_backfill.get(key), "refused": key in d.refused}
                   for key, v in sorted(st.m.items(), key=lambda kv: (-kv[1], kv[0])) if v]
        b_items = [{"key": key, "scope_label": cfg.scope_label("B", key) or "项目、周期：原文未写明", "value": v,
                    "label": a.eng.dims["B"].label(v)} for key, v in sorted(st.b.items()) if v]
        out[cid] = {**asdict(d), "dimensions": dimensions, "m": st.m, "b": st.b, "m_items": m_items, "b_items": b_items,
                    "conflicts": st.conflicts, "superseded_notes": superseded_notes(st, cfg),
                    "terminations": terminations.get(cid, []),
                    "planned": planned, "done": done, "name": st.name, "segment_id": st.segment_id}
    return jsonable_encoder(out)


def customer_brief(a: Assessment, cid: str) -> dict | None:
    """给 AI 助手和方案解读用的客户分级摘要：八个维度、阶段、主行动和待派核实任务。"""
    d, st = a.decisions.get(cid), a.states.get(cid)
    if d is None or st is None:
        return None
    return {
        "customer_id": cid, "name": st.name, "segment_id": st.segment_id,
        "stage": f"{d.stage} {d.stage_name}", "kind": d.kind, "label": d.label, "reason": d.reason,
        "reserve_action": d.reserve_action, "reservable": d.reservable, "refused": d.refused,
        "dimensions": {dim: f"{spec.name}：{spec.label(st.dim(dim))}" for dim, spec in a.eng.dims.items()},
        "tasks": [{"question": t["question"], "ask_role": t["ask_role"], "team": t["team"]}
                  for t in d.tasks if t["dispatch"]],
    }


def recompute(session: Session, trigger: str) -> Assessment:
    a = assess(session)
    for cid, d in a.decisions.items():
        archive = session.get(QualArchive, cid)
        if d.kind == "归档" and "无回应" in d.label:
            if archive is None:
                archive = QualArchive(customer_id=cid, since=d.no_response.get("since") or a.ctx.as_of)
                session.add(archive)
        elif archive and any(x["outcome"] == "answered" and x["date"] >= archive.since
                             for x in a.ctx.contacts.get(cid, [])):
            session.delete(archive)
    sync_tasks(session, a)
    customers = snapshot(a)
    previous = session.exec(select(QualRun).order_by(QualRun.id.desc())).first()
    snap = {"customers": customers, "cohorts": a.cohorts, "rules": a.eng.cfg.model_dump(mode="json")}
    ids = [r.id for r in a.evidence]
    if previous and previous.snapshot == snap and previous.evidence_ids == ids and previous.as_of == a.ctx.as_of:
        return a
    run = QualRun(as_of=a.ctx.as_of, rules_version=a.eng.cfg.version, trigger=trigger, evidence_ids=ids, snapshot=snap)
    session.add(run)
    session.flush()
    if previous:
        record_changes(session, previous, run)
    for scenario in session.exec(select(Scenario)).all():
        if scenario.result is not None:
            scenario.result, scenario.explanation = None, ""
            session.add(scenario)
    return a


def record_changes(session: Session, previous: QualRun, run: QualRun):
    """维度变化留档；降级让最近一份生效方案里这家客户的动作过不了关时，记下被阻断的资源。"""
    from ..models import PlanAnalysis

    plan = session.exec(select(PlanAnalysis).where(PlanAnalysis.status == "effective")
                        .order_by(PlanAnalysis.as_of.desc(), PlanAnalysis.id.desc())).first()
    spent_pairs = set()
    for cid, new in run.snapshot["customers"].items():
        old = previous.snapshot.get("customers", {}).get(cid)
        if not old:
            continue
        changes = []
        for dim, entry in new["dimensions"].items():
            old_dim = old["dimensions"].get(dim, {})
            scoped = {"M": "m", "B": "b"}.get(dim)
            if scoped:
                keys = sorted(set(old.get(scoped, {})) | set(new[scoped]))
                changes.extend((dim, key, old.get(scoped, {}).get(key, 0), new[scoped].get(key, 0)) for key in keys)
            else:
                changes.append((dim, "", old_dim.get("value", 0), entry["value"]))
        for dim, key, before, after in changes:
            if before == after:
                continue
            down = after < before or dim == "C" and before < 0 and abs(after) < abs(before)
            blocked = {}
            blocked_actions = []
            if down and plan:
                unavailable = (set(old["lockable"]) - set(new["lockable"])) | (set(old["reservable"]) - set(new["reservable"]))
                for item in plan.result.get("items", []):
                    pair = (item["action_id"], item["customer_id"])
                    if pair[1] != cid or pair[0] not in unavailable or pair in spent_pairs:
                        continue
                    spent_pairs.add(pair)
                    blocked_actions.append(pair[0])
                    for resource, amount in (item.get("use") or {}).items():
                        resource = "person_days_cap" if resource == "person_days" else resource
                        blocked[resource] = round(blocked.get(resource, 0) + amount, 4)
            session.add(QualChange(run_id=run.id, customer_id=cid, dimension=dim, scope_key=key,
                                   old_value=before, new_value=after, direction="down" if down else "up",
                                   reason=run.trigger, on_date=run.as_of, blocked=blocked, blocked_actions=blocked_actions))


def dashboard(session: Session, a: Assessment) -> dict:
    since = a.ctx.as_of - timedelta(days=a.eng.cfg.setting("week_days", 7) - 1)
    changes = list(session.exec(select(QualChange).where(QualChange.direction == "down", QualChange.on_date >= since,
                                                        QualChange.on_date <= a.ctx.as_of)).all())
    blocked = defaultdict(float)
    for row in changes:
        for rid, amount in (row.blocked or {}).items():
            blocked[rid] += amount
    return {"downgrades": len(changes), "blocked": {r: round(x, 4) for r, x in blocked.items()},
            "from": since, "through": a.ctx.as_of}


def replay_fixture() -> dict:
    return yaml.safe_load((DATA / "fixture_2026-11-18.yaml").read_text(encoding="utf-8"))


def initialize(session: Session, *, replay: bool):
    if enabled(session):
        return
    eng = engine(session)
    day = date.fromisoformat(eng.cfg.setting("replay_date"))
    session.add(Setting(key=CLOCK, value={"as_of": day.isoformat() if replay else None,
                                        "start": (day if replay else business_today()).isoformat()}))
    if replay:
        from .visits import fixture_visit

        fixture = replay_fixture()
        for item in fixture["notes"]:
            cid = item["customer_id"]
            customer = session.get(Customer, cid)
            note = Note(item["id"], cid, item["source"], date.fromisoformat(item["date"]), item["text"],
                        channel=item.get("channel", "oral"), reported=item.get("reported", False),
                        segment_id=customer.segment_id)
            visit = fixture_visit(session, cid, note)  # 回放的证据挂到客户明细里对应的那一行
            write_note(session, eng, note, [[Claim.from_dict(cl) for cl in run] for run in item["runs"]],
                       origin="fixture", visit_id=visit.id if visit else None)
            if visit:
                visit.extract_state, visit.extract_error = "done", ""
                session.add(visit)
        for item in fixture["contacts"]:
            session.add(ContactLog(customer_id=item["customer_id"], on_date=date.fromisoformat(item["date"]),
                                   channel=item["channel"], person=item.get("person", ""), outcome=item["outcome"],
                                   note=item.get("note", "")))
        session.flush()
    recompute(session, "样本回放" if replay else "启用客户分级")
    session.commit()
