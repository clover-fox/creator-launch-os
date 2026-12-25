"""一键重置演示数据：先把当前库整库备份到 data/backups/，再用样例初始化逻辑（sample.load_sample）恢复干净状态。

只对当前配置的数据库做操作（清表后重新装样例），不删除任何文件；规则文件 rules.yaml 不动。
回放证据按样本里存好的两次抽取结果写入，不调用模型。
"""

from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path

from sqlmodel import Session, func, select

from ..config import BACKEND_ROOT
from ..models import (
    CustomerVisit,
    PlanAnalysis,
    QualEvidence,
    SegmentWeight,
    SegmentWeightLog,
    SimBatch,
    VerificationTask,
    WorkItem,
)
from .sample import load_sample

BACKUP_DIR = BACKEND_ROOT / "data" / "backups"


class ResetError(Exception):
    pass


def backup_database(session: Session) -> Path:
    """用 SQLite 在线备份把当前库完整拷一份到 data/backups/<库名>-重置前-<时间戳>.db，返回备份文件路径。"""
    bind = session.get_bind()
    if bind.url.get_backend_name() != "sqlite":
        raise ResetError("只支持 SQLite 数据库的备份和重置")
    stem = Path(bind.url.database).stem if bind.url.database else "memory"
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    path = BACKUP_DIR / f"{stem}-before-reset-{stamp}.db"
    n = 1
    while path.exists():  # 同一秒点了两次：加序号，不覆盖已有备份
        n += 1
        path = BACKUP_DIR / f"{stem}-before-reset-{stamp}-{n}.db"
    src = session.connection().connection.driver_connection  # 和本次会话同一条连接
    dst = sqlite3.connect(path)
    try:
        src.backup(dst)
    finally:
        dst.close()
    return path


def _count(session: Session, model) -> int:
    return session.exec(select(func.count()).select_from(model)).one()


def reset_demo(session: Session) -> dict:
    """备份 → 清空并重新加载样例（19 条拜访 + 2026-11-18 回放证据 + 三轮演示的 11–12 月补充拜访）。
    在途的模拟反馈批次随表清空，后台写回前发现批次不在了就放弃。返回备份文件名和重置后的条数。"""
    backup = backup_database(session)
    session.commit()
    load_sample(session)
    return {
        "backup": backup.name,
        "backup_dir": "backend/data/backups",
        "visits": _count(session, CustomerVisit),
        "evidence": _count(session, QualEvidence),
        "tasks": _count(session, VerificationTask),
        "work_items": {"plan": len(session.exec(select(WorkItem).where(WorkItem.kind == "plan")).all()),
                       "verify": len(session.exec(select(WorkItem).where(WorkItem.kind == "verify")).all())},
        "sim_batches": _count(session, SimBatch),
        "analyses": _count(session, PlanAnalysis),
        "weights": _count(session, SegmentWeight),
        "weight_logs": _count(session, SegmentWeightLog),
    }
