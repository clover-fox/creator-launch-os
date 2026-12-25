"""数据库连接与会话。"""

from __future__ import annotations

from collections.abc import Iterator
from functools import lru_cache

from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine

from . import models  # noqa: F401  注册表结构
from .config import BACKEND_ROOT, get_config


@lru_cache
def get_engine():
    url = get_config().database.url
    if url == "sqlite://":
        return create_engine(
            url,
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
    if url.startswith("sqlite:///") and not url.startswith("sqlite:////"):
        rel = url.removeprefix("sqlite:///")
        path = BACKEND_ROOT / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        url = f"sqlite:///{path}"
    return create_engine(url, connect_args={"check_same_thread": False})


def init_db() -> None:
    engine = get_engine()
    SQLModel.metadata.create_all(engine)
    _add_missing_columns(engine)
    _ensure_indexes(engine)
    _backfill_analysis_status(engine)
    _drop_retired_columns(engine)
    _drop_retired_tables(engine)
    _split_customer_note(engine)


# 已下线的列：资源动作的可投客户、前置动作、前置范围改由客户分级关卡表达。
RETIRED_COLUMNS = {"action": ("eligible_customer_ids", "prerequisite_action_id", "prerequisite_scope"),
                   # 方案分析不再审批或记录操作人
                   "plananalysis": ("approved_by", "approved_at", "approval_reason", "created_by")}


# 已下线的表：旧口径第 30 天复盘的触发规则；第一版原型的旧证据台账和它按新规则重判的留档。
RETIRED_TABLES = ("triggerrule", "legacyrejudge", "evidence")


def _backfill_analysis_status(engine) -> None:
    """方案分析去掉审批前存的记录：批准过的算生效，其余有方案的也算生效（生成即生效），空方案记诊断。"""
    from sqlalchemy import inspect, text

    insp = inspect(engine)
    if not insp.has_table("plananalysis"):
        return
    with engine.begin() as conn:
        conn.execute(text("UPDATE plananalysis SET status = CASE WHEN json_array_length(json_extract(result, '$.items')) > 0 "
                          "THEN 'effective' ELSE 'diagnostic' END WHERE status IS NULL OR status = ''"))


def _drop_retired_tables(engine) -> None:
    from sqlalchemy import text

    with engine.begin() as conn:
        for name in RETIRED_TABLES:
            conn.execute(text(f'DROP TABLE IF EXISTS "{name}"'))


def _drop_retired_columns(engine) -> None:
    """删掉已下线的列。SQLite 3.35 起支持 DROP COLUMN；更早的版本按 SQLite 官方做法重建表，只搬仍在用的列。"""
    from sqlalchemy import inspect, text

    insp = inspect(engine)
    for name, retired in RETIRED_COLUMNS.items():
        if not insp.has_table(name):
            continue
        have = [c["name"] for c in insp.get_columns(name)]
        drop = [c for c in retired if c in have]
        if not drop:
            continue
        try:
            with engine.begin() as conn:
                for col in drop:
                    conn.execute(text(f'ALTER TABLE "{name}" DROP COLUMN "{col}"'))
        except Exception:  # noqa: BLE001  旧版 SQLite 不支持 DROP COLUMN
            table = SQLModel.metadata.tables[name]
            keep = ", ".join(f'"{c}"' for c in have if c in table.columns)
            with engine.begin() as conn:
                conn.execute(text(f'ALTER TABLE "{name}" RENAME TO "{name}__retired"'))
                table.create(conn)
                conn.execute(text(f'INSERT INTO "{name}" ({keep}) SELECT {keep} FROM "{name}__retired"'))
                conn.execute(text(f'DROP TABLE "{name}__retired"'))


def _add_missing_columns(engine) -> None:
    """轻量迁移：模型新增的字段补到已有表上（只加列，不改不删）。"""
    from sqlalchemy import inspect, text

    insp = inspect(engine)
    with engine.begin() as conn:
        for table in SQLModel.metadata.sorted_tables:
            if not insp.has_table(table.name):
                continue
            have = {c["name"] for c in insp.get_columns(table.name)}
            for col in table.columns:
                if col.name in have:
                    continue
                ctype = col.type.compile(engine.dialect)
                default = " DEFAULT ''" if ctype.upper().startswith("VARCHAR") else ""
                if ctype.upper() == "BOOLEAN":
                    default = " DEFAULT 0"
                conn.execute(text(f'ALTER TABLE "{table.name}" ADD COLUMN "{col.name}" {ctype}{default}'))


def _ensure_indexes(engine) -> None:
    """补列之后补索引（老库的新列没有索引）。已存在的跳过，可重复执行。"""
    with engine.begin() as conn:
        for table in SQLModel.metadata.sorted_tables:
            for index in table.indexes:
                index.create(conn, checkfirst=True)


def _split_customer_note(engine) -> None:
    """旧版把客户明细原文拼在备注里："信号（来源）；待核：事项"，拆回各字段。"""
    import re

    from sqlalchemy import text

    pat = re.compile(r"^(.*)（([^（）]*)）；待核：(.*)$")
    with engine.begin() as conn:
        rows = conn.execute(
            text("SELECT id, note FROM customer WHERE known_signal = '' AND note LIKE '%；待核：%'")
        ).all()
        for cid, note in rows:
            m = pat.match(note or "")
            if not m:
                continue
            pending = "" if m.group(3) == "无" else m.group(3)
            conn.execute(
                text("UPDATE customer SET known_signal=:k, source=:s, pending_item=:p, note='' WHERE id=:id"),
                {"k": m.group(1), "s": m.group(2), "p": pending, "id": cid},
            )


def reset_db() -> None:
    engine = get_engine()
    SQLModel.metadata.drop_all(engine)
    SQLModel.metadata.create_all(engine)


def get_session() -> Iterator[Session]:
    with Session(get_engine()) as session:
        yield session
