"""FastAPI 入口：挂载 API 路由，并托管前端构建产物。"""

from __future__ import annotations

import asyncio
import re
from contextlib import asynccontextmanager, suppress
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from sqlmodel import Session, select

from .api import analysis, cockpit, evidence, master, planning, qualification, roadshow, versions, visits, weights, work_items as work_items_api
from .db import get_engine, init_db
from .models import Customer, Segment
from .services import qualification as qual
from .services.sample import drop_retired_settings, load_sample, migrate_qualification
from .services import work_items
from .services.visits import migrate_visits, reset_interrupted

FRONTEND_DIST = Path(__file__).resolve().parents[2] / "frontend" / "dist"


def _check_clock():
    """真实时钟模式下，业务日（Asia/Shanghai）变化时推进一次：释放到期预留、落档、同步任务。"""
    with Session(get_engine()) as session:
        if qual.needs_tick(session):
            qual.tick(session, "日常时钟检查")


async def _run_clock(lock: asyncio.Lock):
    while True:
        await asyncio.sleep(60)
        async with lock:  # 与写请求串行，避免同时写 SQLite
            await asyncio.to_thread(_check_clock)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    with Session(get_engine()) as s:
        drop_retired_settings(s)  # 分配配置已下线：旧库里存着的删掉，启动不报错
        migrate_visits(s)  # 旧库：每家客户按原字段建一行客户明细，已有证据挂上去
        reset_interrupted(s)  # 重启前还在抽取中的行标抽取中断，可补抽
        if s.exec(select(Segment)).first() is None:
            load_sample(s)
        elif not qual.enabled(s):  # 旧口径的库：启用客户分级（客户分级是唯一口径）
            ids = set(s.exec(select(Customer.id)).all())
            migrate_qualification(s, replay=ids == {f"C{i:02}" for i in range(1, 20)})
        qual.backfill_task_dims(s)  # 老库：开着的核实任务补记维度（先于任何重算，可重复执行）
        qual.refresh_judgements(s)  # 规则或校验代码改过：已存证据按原抽取结果重新校验并写回
        work_items.backfill(s)  # 老库回填行动清单：生效方案的动作、进行中的核实任务（可重复执行，不重派）
    timer = asyncio.create_task(_run_clock(_app.state.write_lock))
    try:
        yield
    finally:
        timer.cancel()
        with suppress(asyncio.CancelledError):
            await timer


# 只读的 POST（一句话调方案的试算：要调模型、跑两次求解，不写库），不占写锁
READONLY_POST = re.compile(r"^/api/analyses/\d+/adjust$")


def create_app() -> FastAPI:
    app = FastAPI(title="渠道罗盘 API", version="0.1.0", lifespan=lifespan)
    app.state.write_lock = asyncio.Lock()

    @app.middleware("http")
    async def serialize_writes(request: Request, call_next):
        """GET 只读；写请求与后台时钟共用一把锁，同一时刻只有一个写事务。"""
        if request.method in ("GET", "HEAD", "OPTIONS") or READONLY_POST.match(request.url.path):
            return await call_next(request)
        async with app.state.write_lock:
            return await call_next(request)

    app.include_router(evidence.router)
    app.include_router(analysis.router)
    app.include_router(roadshow.router)
    app.include_router(cockpit.router)
    app.include_router(planning.router)
    app.include_router(versions.router)
    app.include_router(qualification.router)
    app.include_router(weights.router)
    app.include_router(work_items_api.router)
    app.include_router(master.sample_router)
    app.include_router(visits.router)  # 先于 master 的通用 /api/data/{table} 路由
    app.include_router(master.router)

    if FRONTEND_DIST.exists():
        app.mount("/assets", StaticFiles(directory=FRONTEND_DIST / "assets", check_dir=False), name="assets")

        @app.get("/{path:path}", include_in_schema=False)
        def spa(path: str):
            if path.startswith("api/"):  # 未知接口（含已下线的旧口径接口）返回 404，不回落到前端页面
                raise HTTPException(404, "接口不存在")
            f = FRONTEND_DIST / path
            if path and f.is_file():
                return FileResponse(f)
            return FileResponse(FRONTEND_DIST / "index.html")

    return app
