import pytest
from sqlmodel import Session

from app.config import set_profile

set_profile("test")

from app.db import get_engine, reset_db  # noqa: E402
from app.services.sample import load_sample  # noqa: E402


@pytest.fixture()
def session():
    """内存库，加载客户分级样本（2026-11-18 回放，不含三轮演示补充拜访）。"""
    reset_db()
    with Session(get_engine()) as s:
        load_sample(s, demo=False)
        yield s


@pytest.fixture()
def demo_session():
    """内存库，加载完整样例：2026-11-18 回放 + 三轮演示的 11–12 月补充拜访（与「一键重置」一致）。"""
    reset_db()
    with Session(get_engine()) as s:
        load_sample(s)
        yield s
