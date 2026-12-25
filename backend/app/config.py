"""读取 backend/config/<profile>.yaml。

配置值直接写在各环境的 yaml 文件中，不读取操作系统环境变量。
启动时通过 run.py 的 --profile 参数选择环境文件，默认 dev。
"""

from __future__ import annotations

from functools import lru_cache
import os
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field

BACKEND_ROOT = Path(__file__).resolve().parents[1]
CONFIG_DIR = BACKEND_ROOT / "config"

_profile = "dev"


class ProviderConfig(BaseModel):
    base_url: str
    api_key: str | None = None
    model: str
    max_output_tokens: int = 4096
    timeout_seconds: int = 60


class TaskConfig(BaseModel):
    """某个 AI 调用点使用的模型与附加参数。"""

    provider: str | None = None
    extra_body: dict[str, Any] = Field(default_factory=dict)
    temperature: float | None = None


class LlmConfig(BaseModel):
    default_provider: str
    providers: dict[str, ProviderConfig]
    tasks: dict[str, TaskConfig] = Field(default_factory=dict)
    repair_max_retries: int = 1
    agent_max_steps: int = 8


class DatabaseConfig(BaseModel):
    url: str


class SolverConfig(BaseModel):
    time_limit_seconds: float = 5
    action_cap_scope: str = "TOTAL"


class ServerConfig(BaseModel):
    host: str = "127.0.0.1"
    port: int = 8600


class CosConfig(BaseModel):
    bucket: str = Field(default="", pattern=r"^(?:[a-z0-9-]+-[0-9]+)?$")
    region: str = Field(default="", pattern=r"^[a-z0-9-]*$")
    secret_id: str = Field(default="", repr=False)
    secret_key: str = Field(default="", repr=False)
    max_bytes: int = Field(default=1024**3, gt=0, le=5 * 1024**3)

    @property
    def configured(self) -> bool:
        return all((self.bucket, self.region, self.secret_id, self.secret_key))


class AppConfig(BaseModel):
    llm: LlmConfig
    database: DatabaseConfig
    solver: SolverConfig = SolverConfig()
    server: ServerConfig = ServerConfig()
    cos: CosConfig = Field(default_factory=CosConfig)


def set_profile(profile: str) -> None:
    global _profile
    _profile = profile
    get_config.cache_clear()


def get_profile() -> str:
    return _profile


@lru_cache
def get_config() -> AppConfig:
    path = CONFIG_DIR / f"{_profile}.yaml"
    if not path.exists():
        raise FileNotFoundError(
            f"配置文件不存在：{path}。请参考 config/dev.example.yaml 创建。"
        )
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if os.getenv("PORT"):
        data.setdefault("server", {})["port"] = int(os.environ["PORT"])
    return AppConfig.model_validate(data)
