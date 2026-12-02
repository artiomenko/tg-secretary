import json
from types import SimpleNamespace as NS

import httpx
import openai
import pytest

from secretary.common.config import LLMCfg
from secretary.common.llm import LLM, LLMError, ToolsUnsupported


def reply(content=None, tool_calls=None):
    return NS(choices=[NS(message=NS(content=content, tool_calls=tool_calls))])


def call(id_, name, args):
    return NS(id=id_, type="function", function=NS(name=name, arguments=json.dumps(args)))


def bad_request(text):
    resp = httpx.Response(400, request=httpx.Request("POST", "http://test/v1/chat/completions"))
    return openai.BadRequestError(text, response=resp, body=None)


class FakeClient:
    """Mimics AsyncOpenAI: client.chat.completions.create(**kwargs)."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls = []
        self.chat = NS(completions=NS(create=self._create))

    async def _create(self, **kwargs):
        self.calls.append({**kwargs, "messages": list(kwargs["messages"])})
        r = self.replies.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


def make(*replies, **cfg):
    fake = FakeClient(*replies)
    return LLM(LLMCfg(**cfg), client=fake), fake


MSGS = [{"role": "user", "content": "hi"}]


async def test_chat():
    llm, fake = make(reply("  hello \n"), model="m1", temperature=0.1)
    assert await llm.chat(MSGS, max_tokens=50) == "hello"
    kw = fake.calls[0]
    assert kw["model"] == "m1" and kw["temperature"] == 0.1 and kw["max_tokens"] == 50
    llm, _ = make(reply(None))
    assert await llm.chat(MSGS) == ""


async def test_extra_body_passed_only_when_set():
    llm, fake = make(reply("a"))
    await llm.chat(MSGS)
    assert "extra_body" not in fake.calls[0]
    extra = {"chat_template_kwargs": {"enable_thinking": False}}
    llm, fake = make(reply("a"), reply('{"x": 1}'), extra_body=extra)
    await llm.chat(MSGS)
    await llm.chat_json(MSGS)
    assert fake.calls[0]["extra_body"] == extra
    assert fake.calls[1]["extra_body"] == extra and fake.calls[1]["response_format"]


async def test_chat_wraps_errors():
    llm, _ = make(bad_request("nope"))
    with pytest.raises(LLMError):
        await llm.chat(MSGS)


async def test_chat_json_fences():
    llm, fake = make(reply('Sure:\n```json\n{"a": 1}\n```'))
    assert await llm.chat_json(MSGS) == {"a": 1}
    assert fake.calls[0]["response_format"] == {"type": "json_object"}

    llm, fake = make(reply('blah {"b": [1, 2]} trailing'), json_mode=False)
    assert await llm.chat_json(MSGS) == {"b": [1, 2]}
    assert "response_format" not in fake.calls[0]


async def test_chat_json_repair_retry():
    llm, fake = make(reply("not json"), reply('{"ok": true}'))
    assert await llm.chat_json(MSGS) == {"ok": True}
    retry_msgs = fake.calls[1]["messages"]
    assert len(retry_msgs) == 3 and retry_msgs[-1]["role"] == "user"
    assert MSGS == [{"role": "user", "content": "hi"}]        # caller's list untouched


async def test_chat_json_failure():
    llm, _ = make(reply("nope"), reply("[1, 2]"))
    with pytest.raises(LLMError):
        await llm.chat_json(MSGS)


async def test_chat_tools_loop():
    async def lookup(name):
        return f"info about {name}" + "x" * 5000

    def boom():
        raise RuntimeError("kaput")

    llm, fake = make(
        reply(None, [call("c1", "lookup", {"name": "Anna"}), call("c2", "missing", {})]),
        reply("", [call("c3", "boom", {})]),
        reply(" final answer "),
    )
    tools = [{"type": "function", "function": {"name": "lookup", "parameters": {}}}]
    out = await llm.chat_tools(MSGS, tools, {"lookup": lookup, "boom": boom})
    assert out == "final answer"
    assert all(c["tools"] == tools for c in fake.calls)

    msgs = fake.calls[2]["messages"]
    assistant = msgs[1]
    assert assistant == {"role": "assistant", "content": "", "tool_calls": [
        {"id": "c1", "type": "function", "function": {"name": "lookup", "arguments": '{"name": "Anna"}'}},
        {"id": "c2", "type": "function", "function": {"name": "missing", "arguments": "{}"}},
    ]}
    assert msgs[2]["role"] == "tool" and msgs[2]["tool_call_id"] == "c1"
    assert msgs[2]["content"].startswith("info about Anna") and len(msgs[2]["content"]) == 4000
    assert "unknown tool" in msgs[3]["content"]
    assert "kaput" in msgs[5]["content"]


async def test_chat_tools_max_steps_final_call():
    llm, fake = make(
        reply(None, [call("c1", "t", {})]),
        reply(None, [call("c2", "t", {})]),
        reply("done"),
    )
    assert await llm.chat_tools(MSGS, [], {"t": lambda: "ok"}, max_steps=2) == "done"
    assert "tools" not in fake.calls[2]


async def test_tools_unsupported():
    llm, fake = make(tools=False)
    with pytest.raises(ToolsUnsupported):
        await llm.chat_tools(MSGS, [], {})
    assert fake.calls == []

    llm, _ = make(bad_request("This model does not support tools"))
    with pytest.raises(ToolsUnsupported):
        await llm.chat_tools(MSGS, [], {})
