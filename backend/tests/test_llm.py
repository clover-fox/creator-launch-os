"""模型调用层：输入原样发送，不做遮盖（证据抽取、解读、AI 评测共用这一层）。"""

from types import SimpleNamespace

from pydantic import BaseModel

from app.ai import llm

RAW = "C14 导购部李老师，手机13900001111，邮箱li.teacher@example.com，身份证110101199001011234"


class Out(BaseModel):
    ok: bool


class FakeCompletions:
    def __init__(self, sent):
        self.sent = sent

    def create(self, messages, stream=False, **kwargs):
        self.sent.append([dict(m) for m in messages])
        if stream:
            return iter([SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="好"))])])
        message = SimpleNamespace(content='{"ok": true}')
        return SimpleNamespace(choices=[SimpleNamespace(message=message)], usage=None)


def test_all_model_calls_send_raw_text(monkeypatch):
    sent = []
    client = SimpleNamespace(chat=SimpleNamespace(completions=FakeCompletions(sent)))
    monkeypatch.setattr(llm, "_client", lambda task: (client, {"model": "fake"}))
    monkeypatch.setattr(llm, "LOG_ENABLED", False)
    llm.chat_json("extract", "sys", RAW, Out)
    llm.chat_text("explain", "sys", RAW)
    assert list(llm.stream_text("explain", "sys", RAW)) == ["好"]
    assert len(sent) == 3 and all(msgs[-1] == {"role": "user", "content": RAW} for msgs in sent)
    assert not hasattr(llm, "mask")
