"""启动服务：python run.py [--profile dev] [--reload]"""

import argparse

import uvicorn

from app.config import get_config, set_profile

parser = argparse.ArgumentParser()
parser.add_argument("--profile", default="dev", help="配置环境，对应 config/<profile>.yaml")
parser.add_argument("--reload", action="store_true")
args = parser.parse_args()
set_profile(args.profile)
cfg = get_config().server

if args.reload:
    # 热重载会新开进程，需通过工厂函数并在子进程里重新设定环境
    uvicorn.run("app.factory:app", host=cfg.host, port=cfg.port, reload=True, reload_dirs=["app"])
else:
    from app.main import create_app

    uvicorn.run(create_app(), host=cfg.host, port=cfg.port)
