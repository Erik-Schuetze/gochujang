"""Model backends: a real llama.cpp OpenAI-compatible client and a scripted mock.

The adapter is deliberately small.  Native tool calls are preferred; a Qwen-XML
fallback parser exists because llama.cpp versions differ in what they emit.
"""

from __future__ import annotations

import http.client
import json
import re
import socket
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from . import util


class BackendError(RuntimeError):
    pass


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: str
    parsed: dict[str, Any] = field(default_factory=dict)
    parse_error: bool = False


@dataclass
class ChatResult:
    content: str = ""
    reasoning: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    usage: dict[str, Any] = field(default_factory=dict)
    finish_reason: str = ""
    latency: float = 0.0
    raw_finish: Any = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "content": self.content,
            "reasoning": self.reasoning,
            "tool_calls": [
                {"id": t.id, "name": t.name, "arguments": t.arguments,
                 "parsed": t.parsed} for t in self.tool_calls
            ],
            "usage": self.usage,
            "finish_reason": self.finish_reason,
            "latency": round(self.latency, 3),
        }


# --------------------------------------------------------------------------
# Qwen XML fallback
# --------------------------------------------------------------------------
_TC_BLOCK = re.compile(r"<tool_call>\s*(\{.*?\})\s*</tool_call>", re.S)
_FUNCTION_XML = re.compile(r"<function=([^>\s]+)>(.*?)</function>", re.S)
_PARAM_XML = re.compile(r"<parameter=([^>\s]+)>(.*?)</parameter>", re.S)


def parse_tool_calls_from_text(text: str) -> list[ToolCall]:
    calls: list[ToolCall] = []
    for i, raw in enumerate(_TC_BLOCK.findall(text)):
        try:
            obj = json.loads(raw)
        except ValueError:
            continue
        name = obj.get("name") or obj.get("function") or ""
        args = obj.get("arguments", obj.get("parameters", {}))
        parse_error = False
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except ValueError:
                args = {"_raw": args}
                parse_error = True
        if name:
            calls.append(ToolCall(f"xml-{i}", str(name), util.dumps(args),
                                  args if isinstance(args, dict) else {"value": args},
                                  parse_error=parse_error))
    if calls:
        return calls
    for i, (name, body) in enumerate(_FUNCTION_XML.findall(text)):
        params: dict[str, Any] = {}
        for key, value in _PARAM_XML.findall(body):
            params[key.strip()] = _coerce(value.strip())
        calls.append(ToolCall(f"xmlf-{i}", name.strip(), util.dumps(params), params))
    return calls


def _coerce(text: str) -> Any:
    low = text.lower()
    if low in ("true", "false"):
        return low == "true"
    if low in ("null", "none"):
        return None
    try:
        return int(text)
    except ValueError:
        pass
    try:
        return float(text)
    except ValueError:
        return text


# --------------------------------------------------------------------------
# real backend
# --------------------------------------------------------------------------
class LlamaBackend:
    """Minimal streaming client for llama-server's /v1/chat/completions."""

    def __init__(self, host: str, port: int, model: str, *, cfg: dict[str, Any]):
        self.host = host
        self.port = int(port)
        self.model = model
        self.cfg = cfg
        self.last_errors = 0

    def describe(self) -> dict[str, Any]:
        return {"kind": "llama", "host": self.host, "port": self.port,
                "model": self.model, "stream": True}

    def _sample(self, key: str, default: Any, *, plain: bool) -> Any:
        if plain and f"plain_{key}" in self.cfg:
            return self.cfg[f"plain_{key}"]
        return self.cfg.get(key, default)

    def chat(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None,
             *, effort: str = "high", thinking: bool = True,
             max_tokens: int | None = None, temperature: float | None = None,
             timeout_s: float | None = None, tool_choice: Any = None) -> ChatResult:
        # Qwen4's card specifies different sampling for thinking and
        # non-thinking turns; the forced-tool recovery call runs with thinking
        # off and therefore uses the plain_* values.
        plain = not thinking
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "stream": True,
            "stream_options": {"include_usage": True},
            "temperature": float(temperature if temperature is not None
                                else self._sample("temperature", 1.0, plain=plain)),
            "top_p": float(self._sample("top_p", 0.95, plain=plain)),
            "top_k": int(self._sample("top_k", 20, plain=plain)),
            "min_p": float(self._sample("min_p", 0.0, plain=plain)),
            "presence_penalty": float(self._sample("presence_penalty", 0.0, plain=plain)),
            "max_tokens": int(max_tokens if max_tokens is not None
                              else self.cfg.get("max_tokens", 4096)),
            "chat_template_kwargs": {
                "enable_thinking": bool(thinking),
                "preserve_thinking": bool(self.cfg.get("preserve_thinking", False)),
            },
        }
        if thinking:
            payload["chat_template_kwargs"]["reasoning_effort"] = effort
        else:
            # A server launched with ``--reasoning-effort high`` (Qwen4) keeps
            # that default in the template even when this request disables
            # thinking.  The template then raises "Conflicting thinking
            # settings: enable_thinking=false with reasoning_effort=high".
            # Send the model's explicit non-thinking level instead.  Qwen3.8's
            # template has no ``off`` level, so its config leaves this blank.
            non_thinking_effort = str(
                self.cfg.get("non_thinking_effort", "") or "").strip()
            if non_thinking_effort:
                payload["chat_template_kwargs"]["reasoning_effort"] = (
                    non_thinking_effort)
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = tool_choice if tool_choice is not None else "auto"
        body = json.dumps(payload).encode()
        started = time.monotonic()
        timeout = float(timeout_s if timeout_s is not None
                        else self.cfg.get("request_timeout_s", 300))
        stall = float(self.cfg.get("stall_timeout_s", 90))
        result = ChatResult()
        content_parts: list[str] = []
        reasoning_parts: list[str] = []
        calls: dict[int, dict[str, Any]] = {}
        usage: dict[str, Any] = {}
        finish = ""
        try:
            conn = http.client.HTTPConnection(self.host, self.port, timeout=timeout)
            conn.request("POST", "/v1/chat/completions", body=body,
                         headers={"Content-Type": "application/json"})
            resp = conn.getresponse()
            if resp.status != 200:
                detail = resp.read(4000).decode("utf-8", "replace")
                raise BackendError(f"model HTTP {resp.status}: {detail}")
            last_data = time.monotonic()
            while True:
                raw_line = resp.readline()
                if not raw_line:
                    break
                now = time.monotonic()
                if now - last_data > stall:
                    raise BackendError(f"model stalled for {stall:.0f}s")
                if now - started > timeout:
                    raise BackendError(f"model request exceeded {timeout:.0f}s")
                last_data = now
                line = raw_line.decode("utf-8", "replace").strip()
                if not line or line.startswith(":"):
                    continue
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    break
                try:
                    obj = json.loads(data)
                except ValueError:
                    continue
                if obj.get("usage"):
                    usage = obj["usage"]
                for choice in obj.get("choices", []):
                    delta = choice.get("delta") or {}
                    if delta.get("content"):
                        content_parts.append(str(delta["content"]))
                    if delta.get("reasoning_content"):
                        reasoning_parts.append(str(delta["reasoning_content"]))
                    if delta.get("reasoning"):
                        reasoning_parts.append(str(delta["reasoning"]))
                    for tc in delta.get("tool_calls") or []:
                        idx = int(tc.get("index", 0))
                        slot = calls.setdefault(idx, {"id": "", "name": "", "arguments": ""})
                        if tc.get("id"):
                            slot["id"] = tc["id"]
                        fn = tc.get("function") or {}
                        if fn.get("name"):
                            slot["name"] += str(fn["name"])
                        if fn.get("arguments"):
                            slot["arguments"] += str(fn["arguments"])
                    if choice.get("finish_reason"):
                        finish = str(choice["finish_reason"])
            conn.close()
        except (socket.timeout, ConnectionError, OSError) as exc:
            raise BackendError(f"model connection error: {type(exc).__name__}: {exc}")
        finally:
            result.latency = time.monotonic() - started
        result.content = "".join(content_parts)
        result.reasoning = "".join(reasoning_parts)
        result.usage = usage
        result.finish_reason = finish
        for idx in sorted(calls):
            slot = calls[idx]
            if not slot["name"]:
                continue
            parsed: dict[str, Any] = {}
            parse_error = False
            if slot["arguments"].strip():
                try:
                    parsed = json.loads(slot["arguments"])
                except ValueError:
                    parsed = {"_raw": slot["arguments"]}
                    parse_error = True
            result.tool_calls.append(
                ToolCall(slot["id"] or f"native-{idx}", slot["name"],
                         slot["arguments"], parsed if isinstance(parsed, dict) else {},
                         parse_error=parse_error)
            )
        if not result.tool_calls and result.content:
            result.tool_calls = parse_tool_calls_from_text(result.content)
        return result


# --------------------------------------------------------------------------
# mock backend
# --------------------------------------------------------------------------
class MockBackend:
    """Deterministic scripted backend used by tests and `gochujang run --mock`.

    Each script entry may be:
      {"tool_calls": [{"name": ..., "arguments": {...}}, ...], "content": "..."}
      {"content": "..."}
      a callable(messages, tools) -> dict
      a ChatResult
    When the script is exhausted the mock returns `finish` (default: a finish
    tool call) so a loop can always terminate.
    """

    def __init__(self, responses: list[Any] | None = None,
                 default_finish: bool = True, model: str = "mock"):
        self.responses = list(responses or [])
        self.default_finish = default_finish
        self.model = model
        self.calls: list[dict[str, Any]] = []

    def describe(self) -> dict[str, Any]:
        return {"kind": "mock", "model": self.model, "scripted": len(self.responses)}

    def chat(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None,
             *, effort: str = "high", thinking: bool = True,
             max_tokens: int | None = None, temperature: float | None = None,
             timeout_s: float | None = None, tool_choice: Any = None) -> ChatResult:
        started = time.monotonic()
        self.calls.append({
            "messages": messages, "tools": tools, "effort": effort,
            "thinking": thinking, "max_tokens": max_tokens,
            "tool_choice": tool_choice,
        })
        spec: Any
        if self.responses:
            spec = self.responses.pop(0)
        elif self.default_finish:
            spec = {"tool_calls": [{"name": "finish",
                                    "arguments": {"reason": "mock script exhausted"}}]}
        else:
            spec = {"content": "mock complete"}
        if callable(spec):
            spec = spec(messages, tools)
        if isinstance(spec, ChatResult):
            spec.latency = time.monotonic() - started
            return spec
        result = ChatResult(latency=time.monotonic() - started)
        result.content = str(spec.get("content", ""))
        result.reasoning = str(spec.get("reasoning", ""))
        result.usage = spec.get("usage", {})
        result.finish_reason = spec.get("finish_reason", "tool_calls" if spec.get("tool_calls") else "stop")
        for i, tc in enumerate(spec.get("tool_calls", [])):
            if isinstance(tc, ToolCall):
                result.tool_calls.append(tc)
                continue
            name = tc.get("name") or tc.get("function", "")
            args = tc.get("arguments", tc.get("parameters", {}))
            parse_error = False
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except ValueError:
                    args = {"_raw": args}
                    parse_error = True
            result.tool_calls.append(
                ToolCall(tc.get("id", f"mock-{i}"), name, util.dumps(args), args,
                         parse_error=parse_error)
            )
        if not result.tool_calls and result.content:
            result.tool_calls = parse_tool_calls_from_text(result.content)
        return result


def build_backend(cfg: dict[str, Any], *, mode: str = "real",
                  mock_script: list[Any] | None = None) -> Any:
    if mode == "mock":
        return MockBackend(mock_script)
    server = cfg.get("server", cfg)
    return LlamaBackend(str(server.get("host", "127.0.0.1")),
                        int(server.get("port", 8083)),
                        str(server.get("alias", "qwen4-35b-a3b")),
                        cfg=cfg.get("model", cfg))
