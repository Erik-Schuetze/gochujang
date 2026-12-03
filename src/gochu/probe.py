"""Capability probe: measure the installed stack instead of trusting the model card."""

from __future__ import annotations

import json
from typing import Any

from . import util
from .backend import BackendError, LlamaBackend, parse_tool_calls_from_text
from .server import ServerManager, vram_used_mib

SUBMIT_TOOL = {
    "type": "function",
    "function": {
        "name": "submit_test",
        "description": "Submit a single integer test value.",
        "parameters": {
            "type": "object",
            "properties": {"value": {"type": "integer"}},
            "required": ["value"],
            "additionalProperties": False,
        },
    },
}


def _call(backend: LlamaBackend, label: str, messages, **kw) -> dict[str, Any]:
    try:
        result = backend.chat(messages, **kw)
        return {
            "ok": True,
            "label": label,
            "content": util.truncate(result.content, 1200),
            "reasoning_chars": len(result.reasoning),
            "tool_calls": [{"name": t.name, "arguments": t.arguments,
                            "parsed": t.parsed} for t in result.tool_calls],
            "usage": result.usage,
            "latency_s": round(result.latency, 2),
            "finish_reason": result.finish_reason,
        }
    except BackendError as exc:
        return {"ok": False, "label": label, "error": str(exc)}


def run_probe(paths, cfg, *, attach: bool = False, keep: bool = False) -> dict[str, Any]:
    server_cfg = cfg.get("server", {})
    manager = ServerManager(paths, server_cfg)
    started = False
    server_info: dict[str, Any] = {}
    if attach:
        server_info["attach"] = manager.attach()
    else:
        if manager.healthy() and not manager.is_owned_running():
            raise RuntimeError(
                f"a server already answers on :{manager.port}; use --attach only if you "
                "intend to probe a foreign server")
        result = manager.start(wait=True)
        started = bool(result.get("started"))
        server_info["started"] = result
    try:
        vram_before = vram_used_mib()
        health = manager.healthy()
        props = manager.props()
        models = manager.models()
        backend = LlamaBackend(manager.host, manager.port, "qwen3.8-27b",
                               cfg=cfg.get("model", {}))
        tests: dict[str, Any] = {}
        tests["plain"] = _call(
            backend, "plain", [
                {"role": "system", "content": "Answer tersely. No explanation."},
                {"role": "user", "content": "Reply with exactly: OK"},
            ], thinking=False, effort="low", max_tokens=32)
        for effort in ("low", "medium", "xhigh"):
            tests[f"thinking_{effort}"] = _call(
                backend, f"thinking_{effort}", [
                    {"role": "user", "content": "What is 17 * 23? Reply with the number."},
                ], thinking=True, effort=effort, max_tokens=1024)
        tests["native_tool"] = _call(
            backend, "native_tool", [
                {"role": "system", "content": "Use the provided tool. Do not answer in text."},
                {"role": "user", "content": "Call submit_test with value 42."},
            ], tools=[SUBMIT_TOOL], thinking=True, effort="low", max_tokens=512)
        tests["forced_tool"] = _call(
            backend, "forced_tool", [
                {"role": "system", "content": "Use the provided tool. Do not answer in text."},
                {"role": "user", "content": "Submit the value 7."},
            ], tools=[SUBMIT_TOOL], thinking=True, effort="low", max_tokens=512,
            tool_choice={"type": "function", "function": {"name": "submit_test"}})
        xml_call = _call(
            backend, "xml_text", [
                {"role": "user", "content": (
                    "Output exactly this and nothing else:\n"
                    '<tool_call>{"name": "submit_test", "arguments": {"value": 7}}</tool_call>')},
            ], thinking=False, effort="low", max_tokens=128)
        xml_calls = parse_tool_calls_from_text(xml_call.get("content", ""))
        xml_call["fallback_parsed"] = [{"name": c.name, "parsed": c.parsed} for c in xml_calls]
        tests["xml_fallback"] = xml_call
        long_text = ("The quick brown fox jumps over the lazy dog. " * 80)[:3600]
        tests["prefill"] = _call(
            backend, "prefill", [
                {"role": "system", "content": "Answer with one word."},
                {"role": "user", "content": long_text + "\n\nReply: OK"},
            ], thinking=False, effort="low", max_tokens=16)
        vram_after = vram_used_mib()
        probe = {
            "generated_at": util.now_iso(),
            "server": server_info,
            "health": health,
            "props": props,
            "models": models,
            "tests": tests,
            "vram": {"before_mib": round(vram_before, 1), "after_mib": round(vram_after, 1)},
            "config": {
                "context": server_cfg.get("context"),
                "kv_cache": server_cfg.get("cache_type"),
                "speculative": server_cfg.get("speculative"),
                "reasoning_effort_default": server_cfg.get("reasoning_effort"),
                "mmproj": None,
            },
        }
        util.atomic_write(paths.state / "probe.json",
                          json.dumps(probe, indent=2, sort_keys=True))
        _write_doc(paths, probe)
        return probe
    finally:
        if started and not keep:
            server_info["stop"] = manager.stop()


def _write_doc(paths, probe: dict[str, Any]) -> None:
    tests = probe.get("tests", {})
    native = tests.get("native_tool", {})
    forced = tests.get("forced_tool", {})
    xml = tests.get("xml_fallback", {})
    plain = tests.get("plain", {})
    lines = [
        "# Model capabilities (measured)",
        "",
        f"Generated: {probe['generated_at']}",
        "",
        "This file records what the installed stack actually did, not what the model",
        "card claims. Re-run `gochu probe` after any binary/model/template change.",
        "",
        "## Server",
        "",
        f"- Context: {probe.get('config', {}).get('context')}",
        f"- KV cache: {probe.get('config', {}).get('kv_cache')}",
        f"- Speculative decoding: {probe.get('config', {}).get('speculative')}",
        f"- Vision: not loaded (text-only server)",
        f"- VRAM during probe: {probe.get('vram')}",
        "",
        "## Tool calling",
        "",
        f"- Native tool call: {'PASS' if native.get('tool_calls') else 'FAIL'}",
        f"  - calls: {native.get('tool_calls')}",
        f"- Forced tool choice: {'PASS' if forced.get('tool_calls') else 'FAIL'}",
        f"  - calls: {forced.get('tool_calls')}",
        f"- XML fallback parser: {'PASS' if xml.get('fallback_parsed') else 'FAIL'}",
        f"  - parsed: {xml.get('fallback_parsed')}",
        "",
        "## Thinking modes",
        "",
    ]
    for name in ("plain", "thinking_low", "thinking_medium", "thinking_xhigh"):
        t = tests.get(name, {})
        lines.append(f"- {name}: ok={t.get('ok')} latency={t.get('latency_s')}s "
                     f"completion_tokens={t.get('usage', {}).get('completion_tokens')} "
                     f"reasoning_chars={t.get('reasoning_chars')}")
    lines += [
        "",
        "## Prefill",
        "",
        f"- 3.6 KB prompt: latency={tests.get('prefill', {}).get('latency_s')}s, "
        f"prompt_tokens={tests.get('prefill', {}).get('usage', {}).get('prompt_tokens')}",
        "",
        "## Implications adopted by the harness",
        "",
        "- Use native tool calls when available; fall back to the Qwen XML parser.",
        "- Keep sessions at 2-3 model calls per cycle and 32K context until measurements",
        "  justify larger settings.",
        "- Do not resend reasoning traces: `preserve_thinking=false` for older turns.",
        "- Treat these as measurements of this build on this machine, not permanent claims.",
        "",
        "## Caveats",
        "",
        "- Same-model self-evaluation is not independent evidence.",
        "- GPU timing is not bit-reproducible; deterministic experiment code is.",
        "- A failed call here is a finding about the installed stack, not a model-card fact.",
        "",
    ]
    util.atomic_write(paths.docs / "MODEL_CAPABILITIES.md", "\n".join(lines))
