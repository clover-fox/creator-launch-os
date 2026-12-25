"""数字溯源检查：回答中的每个数字、客户/动作编号，必须出现在问题或工具返回结果中。

同时用于线上护栏（助手回答后自动检查）和离线评测。
"""

from __future__ import annotations

import re

# 数字：不属于编号（C03/R1/E01）的一部分
_NUM = re.compile(r"(?<![A-Za-z0-9.])(\d+(?:\.\d+)?)(?![\d])")
# 编号：中文环境下 \b 失效，用显式前后断言
_ID = re.compile(r"(?<![A-Za-z0-9])([CRE]\d{1,3})(?!\d)")
# Markdown 序号：行首"1. "、"### 1."、"**1.**"、"1、"
_LIST_MARK = re.compile(r"^\s*(?:#+\s*)?\**\d+[.、)）]\**\s*", re.M)
# 不需要溯源的常识数字：期限（30/60/90 天）由题目定义
ALWAYS_OK = {"30", "60", "90"}


def _norm_num(x: str) -> str:
    f = float(x)
    return str(int(f)) if f == int(f) else f"{f:g}"


def numbers_in(text: str) -> set[str]:
    text = _LIST_MARK.sub(" ", text)
    return {_norm_num(m) for m in _NUM.findall(text)}


def ids_in(text: str) -> set[str]:
    return set(_ID.findall(text))


def ungrounded(answer: str, sources: str) -> dict[str, list[str]]:
    src_nums = numbers_in(sources) | ALWAYS_OK
    src_ids = ids_in(sources)
    return {
        "numbers": sorted(n for n in numbers_in(answer) if n not in src_nums),
        "ids": sorted(i for i in ids_in(answer) if i not in src_ids),
    }
