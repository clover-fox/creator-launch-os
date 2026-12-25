"""大模型调用：OpenAI 兼容接口（阿里云百炼 / DeepSeek）。

- 每个调用点（task）可单独配置服务和附加参数
- JSON 输出：response_format=json_object + Pydantic 校验 + 一次修复重试
- 输入原样发送给模型，并记录调用日志
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Iterator
from typing import Any, TypeVar

from openai import OpenAI
from pydantic import BaseModel, ValidationError
from sqlmodel import Session

from ..config import get_config
from ..db import get_engine
from ..models import LlmCallLog

T = TypeVar("T", bound=BaseModel)

# 评测时关闭调用日志（评测不写业务库）
LOG_ENABLED = True


class LlmError(RuntimeError):
    pass


class LlmNotConfigured(LlmError):
    pass


def _provider(task: str):
    cfg = get_config().llm
    tcfg = cfg.tasks.get(task)
    name = (tcfg.provider if tcfg and tcfg.provider else None) or cfg.default_provider
    p = cfg.providers[name]
    if not p.api_key:
        raise LlmNotConfigured(f"模型服务 {name} 未配置 api_key（见 backend/config/<环境>.yaml）")
    return p, tcfg


def _client(task: str):
    p, tcfg = _provider(task)
    client = OpenAI(api_key=p.api_key, base_url=p.base_url, timeout=p.timeout_seconds)
    kwargs: dict[str, Any] = {"model": p.model, "max_tokens": p.max_output_tokens}
    if tcfg:
        if tcfg.extra_body:
            kwargs["extra_body"] = tcfg.extra_body
        if tcfg.temperature is not None:
            kwargs["temperature"] = tcfg.temperature
    return client, kwargs


def is_configured(task: str = "extract") -> bool:
    try:
        _provider(task)
        return True
    except (LlmNotConfigured, KeyError):
        return False


def _log(task: str, model: str, started: float, usage=None, valid=True, repaired=False, error=""):
    if not LOG_ENABLED:
        return
    try:
        with Session(get_engine()) as s:
            s.add(
                LlmCallLog(
                    task=task,
                    model=model,
                    input_tokens=getattr(usage, "prompt_tokens", None),
                    output_tokens=getattr(usage, "completion_tokens", None),
                    latency_ms=int((time.time() - started) * 1000),
                    valid=valid,
                    repaired=repaired,
                    error=error[:500],
                )
            )
            s.commit()
    except Exception:  # 日志失败不影响主流程
        pass


def chat(task: str, messages: list[dict], **extra) -> Any:
    """一次普通调用，返回 OpenAI 的 message 对象。"""
    client, kwargs = _client(task)
    kwargs.update(extra)
    started = time.time()
    try:
        resp = client.chat.completions.create(messages=messages, **kwargs)
    except Exception as e:  # noqa: BLE001
        _log(task, kwargs["model"], started, valid=False, error=str(e))
        raise LlmError(f"模型调用失败：{e}") from e
    _log(task, kwargs["model"], started, resp.usage)
    return resp.choices[0].message


def chat_text(task: str, system: str, user: str) -> str:
    msg = chat(task, [{"role": "system", "content": system}, {"role": "user", "content": user}])
    return (msg.content or "").strip()


def stream_text(task: str, system: str, user: str) -> Iterator[str]:
    client, kwargs = _client(task)
    started = time.time()
    try:
        stream = client.chat.completions.create(
            messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
            stream=True,
            **kwargs,
        )
        for chunk in stream:
            if chunk.choices and chunk.choices[0].delta.content:
                yield chunk.choices[0].delta.content
    except Exception as e:  # noqa: BLE001
        _log(task, kwargs["model"], started, valid=False, error=str(e))
        raise LlmError(f"模型调用失败：{e}") from e
    _log(task, kwargs["model"], started)


def _parse_json(text: str) -> Any:
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
    return json.loads(text)


def chat_json(
    task: str,
    system: str,
    user: str,
    schema: type[T],
    extra_check=None,
) -> tuple[T, dict]:
    """要求模型输出 JSON，校验失败时带着错误反馈修复一次。

    extra_check(obj) 返回错误列表（业务校验，如引用必须出现在原文中）。
    返回 (结果, 元信息)。
    """
    cfg = get_config().llm
    client, kwargs = _client(task)
    messages = [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]
    meta = {"model": kwargs["model"], "attempts": 0, "repaired": False, "errors": []}
    for attempt in range(cfg.repair_max_retries + 1):
        meta["attempts"] = attempt + 1
        started = time.time()
        try:
            resp = client.chat.completions.create(
                messages=messages, response_format={"type": "json_object"}, **kwargs
            )
        except Exception as e:  # noqa: BLE001
            _log(task, kwargs["model"], started, valid=False, error=str(e))
            raise LlmError(f"模型调用失败：{e}") from e
        content = resp.choices[0].message.content or ""
        errors: list[str] = []
        obj = None
        try:
            obj = schema.model_validate(_parse_json(content))
            if extra_check:
                errors = extra_check(obj)
        except (json.JSONDecodeError, ValidationError) as e:
            errors = [f"输出不符合格式：{str(e)[:800]}"]
        _log(task, kwargs["model"], started, resp.usage, valid=not errors, repaired=attempt > 0,
             error="; ".join(errors))
        if not errors and obj is not None:
            meta["repaired"] = attempt > 0
            return obj, meta
        meta["errors"].extend(errors)
        messages += [
            {"role": "assistant", "content": content},
            {
                "role": "user",
                "content": "上面的输出没有通过校验，请只修正以下问题后重新输出完整 JSON：\n- "
                + "\n- ".join(errors),
            },
        ]
    raise LlmError("模型输出多次未通过校验：" + "；".join(meta["errors"][-3:]))
