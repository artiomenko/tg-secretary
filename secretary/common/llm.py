"""OpenAI-compatible LLM client.

Uses `openai.AsyncOpenAI(base_url=cfg.base_url, api_key=cfg.api_key or "none",
timeout=cfg.timeout, max_retries=cfg.max_retries)`. A pre-built client may be injected
(tests pass a fake object exposing `.chat.completions.create(**kwargs)` returning an
object shaped like the OpenAI SDK response).
"""
from __future__ import annotations

import inspect
import json
import re
from typing import Any, Awaitable, Callable

import openai

from .config import LLMCfg

ToolHandler = Callable[..., Awaitable[str] | str]

_TOOL_RESULT_MAX = 4000
_FENCE = re.compile(r"```(?:json|JSON)?\s*(.*?)```", re.S)
_JSON_RETRY = ("Your previous reply was not valid JSON. Reply with a single valid JSON object only, "
               "no prose and no code fences.")


class LLMError(RuntimeError):
    pass


class ToolsUnsupported(LLMError):
    """Raised by chat_tools when cfg.tools is False or the endpoint rejects tools."""


def _parse_json(text: str) -> dict[str, Any] | None:
    """Whole text, else the first ``` fenced block, else the first '{' .. last '}' span."""
    text = (text or "").strip()
    candidates = [text]
    m = _FENCE.search(text)
    if m:
        candidates.append(m.group(1).strip())
    i, j = text.find("{"), text.rfind("}")
    if 0 <= i < j:
        candidates.append(text[i:j + 1])
    for c in candidates:
        try:
            obj = json.loads(c)
        except ValueError:
            continue
        if isinstance(obj, dict):
            return obj
    return None


class LLM:
    def __init__(self, cfg: LLMCfg, client: Any | None = None):
        self.cfg = cfg
        self._json_mode = cfg.json_mode
        self.client = client if client is not None else openai.AsyncOpenAI(
            base_url=cfg.base_url, api_key=cfg.api_key or "none",
            timeout=cfg.timeout, max_retries=cfg.max_retries,
        )

    async def _create(self, messages: list[dict[str, Any]], *, temperature: float | None = None,
                      max_tokens: int | None = None, **extra: Any) -> Any:
        """One completion call; returns choices[0].message."""
        kwargs: dict[str, Any] = {
            "model": self.cfg.model,
            "messages": messages,
            "temperature": self.cfg.temperature if temperature is None else temperature,
            **extra,
        }
        if max_tokens is not None:
            kwargs["max_tokens"] = max_tokens
        if self.cfg.extra_body:
            kwargs["extra_body"] = dict(self.cfg.extra_body)
        try:
            resp = await self.client.chat.completions.create(**kwargs)
        except openai.BadRequestError as e:
            if "tools" in extra and "tool" in str(e).lower():
                raise ToolsUnsupported(str(e)) from e
            raise LLMError(f"LLM request rejected: {e}") from e
        except openai.OpenAIError as e:
            raise LLMError(f"LLM request failed: {e}") from e
        if not getattr(resp, "choices", None):
            raise LLMError("LLM returned no choices")
        return resp.choices[0].message

    async def chat(self, messages: list[dict[str, Any]], *, temperature: float | None = None,
                   max_tokens: int | None = None) -> str:
        """Return assistant text (stripped). Wrap SDK errors in LLMError."""
        msg = await self._create(messages, temperature=temperature, max_tokens=max_tokens)
        return (msg.content or "").strip()

    async def _json_reply(self, messages: list[dict[str, Any]], max_tokens: int | None) -> str:
        if self._json_mode:
            try:
                msg = await self._create(messages, max_tokens=max_tokens,
                                         response_format={"type": "json_object"})
                return (msg.content or "").strip()
            except LLMError as e:
                if "response_format" not in str(e):
                    raise
                self._json_mode = False      # endpoint rejects it: stop sending it
        return await self.chat(messages, max_tokens=max_tokens)

    async def chat_json(self, messages: list[dict[str, Any]], *, max_tokens: int | None = None) -> dict[str, Any]:
        """Ask for a JSON object. If cfg.json_mode, pass response_format={"type":"json_object"}.
        Parse the reply (strip ``` fences, else take the first {...} block). On parse failure,
        retry once with an extra user message asking for valid JSON only. Raise LLMError if still invalid."""
        text = await self._json_reply(messages, max_tokens)
        obj = _parse_json(text)
        if obj is not None:
            return obj
        retry = [*messages, {"role": "assistant", "content": text}, {"role": "user", "content": _JSON_RETRY}]
        text = await self._json_reply(retry, max_tokens)
        obj = _parse_json(text)
        if obj is None:
            raise LLMError(f"LLM did not return valid JSON: {text[:200]!r}")
        return obj

    async def _run_tool(self, call: Any, handlers: dict[str, ToolHandler]) -> str:
        name = call.function.name
        handler = handlers.get(name)
        if handler is None:
            return f"error: unknown tool {name!r}"
        try:
            args = json.loads(call.function.arguments or "{}")
            if not isinstance(args, dict):
                raise ValueError("arguments must be a JSON object")
            result = handler(**args)
            if inspect.isawaitable(result):
                result = await result
        except Exception as e:  # noqa: BLE001 - reported back to the model
            return f"error: {type(e).__name__}: {e}"
        return str(result)[:_TOOL_RESULT_MAX]

    async def chat_tools(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]],
                         handlers: dict[str, ToolHandler], *, max_steps: int = 4) -> str:
        """Tool-calling loop (OpenAI `tools` format). Each step: call model; for every tool_call,
        run handlers[name](**json_args) (await if coroutine), append the tool result message
        (content truncated to 4000 chars; unknown tool or handler exception -> error text);
        stop when the model answers without tool calls or after max_steps (then one final call
        without tools). Raise ToolsUnsupported if cfg.tools is False or the API returns a 400
        mentioning tools."""
        if not self.cfg.tools:
            raise ToolsUnsupported("tools are disabled in config (llm.tools = false)")
        msgs = list(messages)
        for _ in range(max_steps):
            msg = await self._create(msgs, tools=tools)
            calls = getattr(msg, "tool_calls", None) or []
            if not calls:
                return (msg.content or "").strip()
            msgs.append({
                "role": "assistant",
                "content": msg.content or "",
                "tool_calls": [
                    {"id": c.id, "type": "function",
                     "function": {"name": c.function.name, "arguments": c.function.arguments or "{}"}}
                    for c in calls
                ],
            })
            for c in calls:
                msgs.append({"role": "tool", "tool_call_id": c.id, "content": await self._run_tool(c, handlers)})
        return await self.chat(msgs)
