"""AI 分级抽取：模型从纪要原文抽取各维度的说法，规则引擎逐条校验、定级。"""

from __future__ import annotations

from datetime import date
from typing import Literal

from pydantic import BaseModel, Field

from ..models import Customer
from .llm import chat_json


class QualificationClaim(BaseModel):
    kind: Literal["dim", "fact", "defer"] = "dim"
    dim: str = ""
    name: str = ""
    value: int = Field(ge=-9, le=9, strict=True)
    quote: str
    speaker: str = ""
    role: str = ""
    subject: str = ""
    fact_date: date | None = None
    polarity: Literal["affirm", "negate"] = "affirm"
    tense: Literal["", "past", "planned"] = ""
    action: str | None = None
    project: str | None = None
    period: str | None = None
    elements: dict = Field(default_factory=dict)
    tags: dict = Field(default_factory=dict)
    reported: bool = False
    covers: list[str] = Field(default_factory=list)
    corrects: bool = False
    until: date | None = None


class QualificationExtraction(BaseModel):
    claims: list[QualificationClaim]


# 系统提示、两次独立调用都在这里：线上录入和 AI 评测（app/evals/extract_eval.py）共用，结果一致
SYSTEM = (
    "你是客户分级事实抽取器。只输出一个 JSON 对象，claims 是数组。"
    "每条说法必填 value（JSON 整数，例如 -1，不加引号）和 quote（原文中的连续引文）。"
    "按实际内容填写 kind（dim/fact/defer）、dim、name、subject、speaker、role、polarity（affirm/negate）、"
    "tense（past/planned）、action、project、period。elements 和 tags 是 JSON 对象，covers 是字符串数组。"
    "reported 和 corrects 是布尔值 true/false。fact_date 和 until 只接受 YYYY-MM-DD。"
    "没有内容的可选字段直接省略，日期不用空字符串。没有可抽取的说法时输出 {\"claims\": []}。"
    "格式示例（仅演示结构）：{\"claims\":[{\"kind\":\"dim\",\"dim\":\"M\",\"value\":-1,"
    "\"quote\":\"原文中的一句话\",\"polarity\":\"negate\",\"elements\":{},\"reported\":false}]}。"
    "引文逐字连续，同一主体、时态及动作。M3 已完成必须填 tense=past，M2 约定必须填 tense=planned。主体不明或证据不足时记 0。"
    "speaker、role 只填原文里写出的说话人职务（如原文“店长愿意听介绍”填店长）；原文没写是谁说的就省略，"
    "不要按来源补“受访者”“对接销售”“客户”“门店”之类的泛称，也不要把前一句的职务套到后一句。"
    "预算采购（B）的 project、period 只填引文里写出的项目和预算周期，没写就省略，不要推断。"
    "元素取自引文。转述标 reported。只有明确更正才标 corrects。"
    "subject、covers 填客户编号；原文只写门店名时，按客户名称对照表填对应编号。"
    "提示里给的客群背景只帮助理解，quote 只能取自要抽取的纪要原文。"
)


def background_text(segment) -> str:
    """客户所属客群的「已知信号」「仍需验证」，作为背景交给模型；证据仍只能引用这家客户自己的原话。"""
    if segment is None or segment.signal_deleted or not (segment.known_signal or segment.to_verify):
        return ""
    return (f"背景（客群 {segment.id} {segment.name} 的整体情况，不是这家客户说的话）："
            f"已知信号「{segment.known_signal}」；仍需验证「{segment.to_verify}」。"
            "背景只帮助理解，证据必须引用下面这家客户自己那一行纪要的原话，不得引用背景。\n")


def extraction_runs(eng, customer: Customer, text: str, fact_date: date, channel: str, background: str = ""):
    """调用模型两次独立抽取，返回 ([第 1 次说法, 第 2 次说法], 调用信息)。不写数据库。"""
    from ..rules.qualification import Claim

    fields = {d: {"levels": spec.levels, "fields": spec.fields, "required": eng.val["elements"].get(d, {})}
              for d, spec in eng.dims.items()}
    # 要素的意思：只给名字时模型对 accept 这类布尔要素拿不准（同一句话一次填一次不填）。这里写清含义和对应的原文用词；
    # 校验照旧要求「模型填了 + 引文里真有这些词」两样都对，不放松
    from ..rules.qualification import ELEMENT_LABELS

    vocab = eng.val.get("affirmation_vocab", {})
    used = sorted({el for d in eng.val["elements"].values() for els in d.values() for el in els})
    glossary = {el: ELEMENT_LABELS.get(el, el) + (f"（布尔：引文里客户本人明确表示，且原文用了 {vocab[el]} 之一时填 true）"
                                                  if el in vocab else "") for el in used}
    user = (f"客户编号 {customer.id}，记录日期 {fact_date}，来源 {channel}。"
            f"维度规则 {fields}。elements 里各要素的意思 {glossary}。动作词表 {list(eng.cfg.m_actions)}，事实 {eng.cfg.facts}。"
            f"客户名称对照表 {eng.cfg.customer_names}。"
            f"{background}"
            f"请抽取以下纪要：\n{text}")
    results, meta = [], []
    for _ in range(2):
        obj, info = chat_json("extract", SYSTEM, user, QualificationExtraction)
        # 模型仍可能把门店名原样写进 subject、covers：按对照表换成客户编号（只改抽取结果，不改原文）
        results.append([Claim.from_dict({**cl.model_dump(), "subject": eng.cfg.customer_id_of(cl.subject) if cl.subject else "未知",
                                         "covers": [eng.cfg.customer_id_of(x) for x in cl.covers], "structured": False})
                        for cl in obj.claims if cl.kind != "fact" or cl.name in eng.cfg.facts])
        meta.append(info)
    return results, meta
