"""加载选题 01 的客户分级样本：平台模拟数据和 2026-11-18 回放纪要。"""

from __future__ import annotations

import csv
from datetime import date
from pathlib import Path

from sqlmodel import Session, delete

from ..config import BACKEND_ROOT
from ..models import (
    SegmentWeight,
    SegmentWeightLog,
    Action,
    ActionCategory,
    Customer,
    CustomerVisit,
    ContactLog,
    QualArchive,
    QualChange,
    QualEvidence,
    QualRun,
    LedgerEntry,
    LlmCallLog,
    PhaseLimit,
    PlanAnalysis, PlanVersion,
    RawNote,
    Review,
    Scenario,
    Segment,
    Setting,
    SimBatch,
    VerificationTask,
    WorkItem,
)

SAMPLE_DIR = BACKEND_ROOT / "data" / "sample"
SAMPLE_YEAR = 2026

CATEGORY_MAP = {"客户活动": ActionCategory.EVENT, "深度评估或培训": ActionCategory.DEEP}


def read_csv(path: Path) -> list[dict[str, str]]:
    with path.open(encoding="utf-8-sig", newline="") as f:
        return [{k.strip(): (v or "").strip() for k, v in row.items()} for row in csv.DictReader(f)]


def _num(text: str) -> float | None:
    return float(text) if text not in ("", None) else None


def _int(text: str) -> int | None:
    return int(float(text)) if text not in ("", None) else None


def _mmdd(text: str) -> date | None:
    if not text:
        return None
    if len(text) == 5:
        m, d = text.split("-")
        return date(SAMPLE_YEAR, int(m), int(d))
    return date.fromisoformat(text)


def clear_all(session: Session) -> None:
    for model in (
        QualChange,
        QualRun,
        QualEvidence,
        QualArchive,
        ContactLog,
        LlmCallLog,
        LedgerEntry,
        PlanVersion,
        PlanAnalysis,
        Review,
        SimBatch,
        WorkItem,
        VerificationTask,
        Scenario,
        RawNote,
        CustomerVisit,
        Customer,
        Action,
        Segment,
        PhaseLimit,
        Setting,
        SegmentWeight,
        SegmentWeightLog,
    ):
        session.exec(delete(model))
    session.commit()


def load_sample(session: Session, *, demo: bool = True) -> dict[str, int]:
    """清空数据后加载客户分级样本：基础数据 + 2026-11-18 回放；demo=True 时再加三轮演示的 11–12 月补充拜访。"""
    clear_all(session)

    for row in read_csv(SAMPLE_DIR / "资源上限_模拟数据.csv"):
        is_all = row["阶段"].startswith("90")
        session.add(
            PhaseLimit(
                id="ALL" if is_all else "FIRST",
                name=row["阶段"],
                days=90 if is_all else 30,
                budget_wan=_num(row["预算_万元"]),
                person_days_cap=_num(row["全团队人天"]),
                event_cap=_int(row["活动上限"]),
                deep_cap=_int(row["深度项上限"]),
            )
        )

    for row in read_csv(SAMPLE_DIR / "客户信号_模拟数据.csv"):
        session.add(
            Segment(
                id=row["客群编号"],
                name=row["客群"],
                known_signal=row["已知信号"],
                to_verify=row["仍需验证"],
            )
        )
    session.flush()

    for row in read_csv(SAMPLE_DIR / "资源动作_模拟数据.csv"):
        session.add(
            Action(
                id=row["动作编号"],
                segment_id=row["客群编号"],
                name=row["动作"],
                category=CATEGORY_MAP[row["场次类别"]],
                unit_cost_wan=float(row["单次成本_万元"]),
                unit_person_days=float(row["单次人天"]),
                count_cap=_int(row["单项次数上限"]),
            )
        )

    seg_names = {
        r["客群编号"]: r["客群"] for r in read_csv(SAMPLE_DIR / "客户信号_模拟数据.csv")
    }
    # 题目原表 19 行就是 19 家客户各一次拜访：每家客户一行客户明细，回放的证据挂到这一行上
    for row in read_csv(SAMPLE_DIR / "客户明细_补充.csv"):
        session.add(
            CustomerVisit(
                customer_id=row["客户ID"],
                last_contact=_mmdd(row["最近接触"]),
                known_signal=row["已知信号"],
                source=row["证据来源"],
                status=row["当前状态"],
                pending_item=row["待核事项"],
            )
        )
        session.add(
            Customer(
                id=row["客户ID"],
                segment_id=row["客群编号"],
                name=row.get("客户名称") or f"{row['城市']}{seg_names.get(row['客群编号'], '')}".replace(
                    "门店连锁零售", "门店"
                ).replace("总部连锁零售", "连锁总部"),
                city=row["城市"],
                last_contact=_mmdd(row["最近接触"]),
                known_signal=row["已知信号"],
                source=row["证据来源"],
                status=row["当前状态"],
                pending_item=row["待核事项"],
            )
        )
    session.flush()

    session.add(Scenario(name="首轮分级方案", description="按客户分级预留关卡求解", created_by="system"))
    session.commit()
    migrate_qualification(session, replay=True)
    demo_visits = load_demo_visits(session) if demo else 0
    return {
        "demo_visits": demo_visits,
        "segments": len(seg_names),
        "customers": 19,
    }


DEMO_FIXTURE = BACKEND_ROOT / "data" / "qualification" / "fixture_demo_rounds.yaml"
DEMO_NOTE = "样例数据（三轮演示补充拜访）"


def load_demo_visits(session: Session) -> int:
    """三轮演示的 11–12 月补充拜访：按存好的两次抽取结果写入（不调用模型），挂到各自的客户明细行。
    晚于回放日 11-18，按分析日期截面逐轮生效。返回写入的拜访条数。"""
    import yaml

    from ..rules.qualification import Claim, Note
    from . import qualification as qual
    from .visits import sync_customer

    if not DEMO_FIXTURE.exists():
        return 0
    eng = qual.engine(session)
    notes = yaml.safe_load(DEMO_FIXTURE.read_text(encoding="utf-8"))["notes"]
    for item in notes:
        cid = item["customer_id"]
        customer = session.get(Customer, cid)
        if customer is None:
            continue
        day = date.fromisoformat(item["date"])
        visit = CustomerVisit(customer_id=cid, last_contact=day, known_signal=item["text"], source=item["source"],
                              status=item.get("status", ""), pending_item=item.get("pending_item", ""),
                              note=DEMO_NOTE, extract_state="done")
        session.add(visit)
        session.flush()
        note = Note(item["id"], cid, item["source"], day, item["text"], channel=item.get("channel", "oral"),
                    reported=item.get("reported", False), segment_id=customer.segment_id)
        qual.write_note(session, eng, note, [[Claim.from_dict(cl) for cl in run] for run in item["runs"]],
                        origin="fixture", visit_id=visit.id)
        sync_customer(session, cid)
    session.flush()
    qual.recompute(session, "样例补充拜访")
    session.commit()
    return len(notes)


def migrate_qualification(session: Session, *, replay: bool):
    from .qualification import initialize

    initialize(session, replay=replay)


RETIRED_SETTINGS = ("allocation",)  # 已下线的分配配置：旧库里存着的启动时删掉


def drop_retired_settings(session: Session) -> bool:
    """旧库启动时删掉已下线的分配配置（Setting("allocation")），不报错；没有就什么都不做。"""
    rows = [row for key in RETIRED_SETTINGS if (row := session.get(Setting, key))]
    for row in rows:
        session.delete(row)
    if rows:
        session.commit()
    return bool(rows)
