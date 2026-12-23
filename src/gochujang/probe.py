"""Capability probe: measure the installed stack instead of trusting the model card."""

from __future__ import annotations

import json
from typing import Any

from . import util
from .backend import BackendError, LlamaBackend, parse_tool_calls_from_text
from .server import ServerManager, vram_total_mib, vram_used_mib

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

NEEDLE = "The access code is 7391."
_FILLER_A = (
    "The observatory log records routine calibration runs, weather notes, "
    "and instrument drift readings. Nothing in this passage changes the "
    "procedure. "
)
_FILLER_B = (
    "A separate appendix lists routine inventory counts and shelf locations "
    "for the archive; the totals are not used here. "
)


def long_context_prompt(tokens: int = 12000, filler: str = _FILLER_A,
                        needle: str | None = NEEDLE) -> str:
    """Deterministic filler long enough for a ~``tokens``-token prompt.

    No tokenizer is available harness-side, so this leans on a rough
    tokens-per-word ratio.  The exact count is measured from ``usage``.
    """
    chunk = filler * 40
    chunks = max(2, tokens // 1200)
    parts = [chunk for _ in range(chunks)]
    if needle:
        parts.insert(len(parts) // 2, needle)
    return "\n\n".join(parts)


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
            "requested": {key: kw.get(key) for key in
                          ("effort", "thinking", "max_tokens") if key in kw},
        }
    except BackendError as exc:
        return {"ok": False, "label": label, "error": str(exc)}


def _probe_efforts(value: Any) -> list[str]:
    items = value if isinstance(value, (list, tuple)) else [value]
    efforts = [str(item).strip() for item in items if str(item).strip()]
    return efforts or ["low", "high", "xhigh"]


def run_probe(paths, cfg, *, attach: bool = False, keep: bool = False) -> dict[str, Any]:
    server_cfg = cfg.get("server", {})
    model_cfg = cfg.get("model", {})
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
        backend = LlamaBackend(manager.host, manager.port, manager.alias,
                               cfg=model_cfg)
        efforts = _probe_efforts(server_cfg.get("probe_efforts"))
        tests: dict[str, Any] = {}
        tests["plain"] = _call(
            backend, "plain", [
                {"role": "system", "content": "Answer tersely. No explanation."},
                {"role": "user", "content": "Reply with exactly: OK"},
            ], thinking=False, effort="off", max_tokens=32)
        for effort in efforts:
            tests[f"thinking_{effort}"] = _call(
                backend, f"thinking_{effort}", [
                    {"role": "user", "content": "What is 17 * 23? Reply with the number."},
                ], thinking=True, effort=effort, max_tokens=2048)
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
            ], thinking=False, effort="off", max_tokens=128)
        xml_calls = parse_tool_calls_from_text(xml_call.get("content", ""))
        xml_call["fallback_parsed"] = [{"name": c.name, "parsed": c.parsed} for c in xml_calls]
        tests["xml_fallback"] = xml_call
        long_text = ("The quick brown fox jumps over the lazy dog. " * 80)[:3600]
        tests["prefill"] = _call(
            backend, "prefill", [
                {"role": "system", "content": "Answer with one word."},
                {"role": "user", "content": long_text + "\n\nReply: OK"},
            ], thinking=False, effort="off", max_tokens=16)
        context_call = _call(
            backend, "long_context", [
                {"role": "system", "content": "Answer from the document. Be brief."},
                {"role": "user", "content": (
                    long_context_prompt() +
                    "\n\nWhat is the access code? Reply with the four digits only.")},
            ], thinking=False, effort="off", max_tokens=16)
        context_call["found"] = "7391" in str(context_call.get("content", ""))
        tests["long_context"] = context_call
        # A different filler keeps prompt caching from hiding the prefill cost.
        tests["long_prefill"] = _call(
            backend, "long_prefill", [
                {"role": "system", "content": "Answer with one word."},
                {"role": "user", "content": (
                    long_context_prompt(needle=None, filler=_FILLER_B) +
                    "\n\nReply: OK")},
            ], thinking=False, effort="off", max_tokens=16)
        vram_after = vram_used_mib()
        vram_total = vram_total_mib()
        probe = {
            "generated_at": util.now_iso(),
            "server": server_info,
            "health": health,
            "props": props,
            "models": models,
            "tests": tests,
            "vram": {
                "before_mib": round(vram_before, 1),
                "after_mib": round(vram_after, 1),
                "total_mib": round(vram_total, 1),
                "headroom_mib": round(vram_total - vram_after, 1) if vram_total else None,
            },
            "config": {
                "alias": manager.alias,
                "model": server_cfg.get("model"),
                "draft_model": server_cfg.get("draft_model") or None,
                "template": server_cfg.get("template") or None,
                "mmproj": server_cfg.get("mmproj") or None,
                "context": server_cfg.get("context"),
                "kv_cache": server_cfg.get("cache_type"),
                "n_cpu_moe": server_cfg.get("n_cpu_moe"),
                "load_mode": server_cfg.get("load_mode"),
                "lazy_mode": server_cfg.get("lazy_mode"),
                "speculative": server_cfg.get("speculative"),
                "spec_draft_n_max": server_cfg.get("spec_draft_n_max"),
                "reasoning_effort_default": server_cfg.get("reasoning_effort"),
                "probe_efforts": efforts,
                "sampling": {key: model_cfg.get(key) for key in (
                    "temperature", "top_p", "top_k", "min_p", "presence_penalty",
                    "plain_temperature", "plain_top_p", "plain_top_k", "plain_min_p",
                    "plain_presence_penalty")},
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
    config = probe.get("config", {})
    native = tests.get("native_tool", {})
    forced = tests.get("forced_tool", {})
    xml = tests.get("xml_fallback", {})
    prefill = tests.get("prefill", {})
    long_context = tests.get("long_context", {})
    long_prefill = tests.get("long_prefill", {})
    lines = [
        "# Model capabilities (measured)",
        "",
        f"Generated: {probe['generated_at']}",
        "",
        "This file records what the installed stack actually did, not what the model",
        "card claims. Re-run `gochujang probe` after any binary/model/template change.",
        "",
        "## Server",
        "",
        f"- Alias: {config.get('alias')}",
        f"- Model: {config.get('model')}",
        f"- MTP draft model: {config.get('draft_model') or 'not configured'}",
        f"- Chat template: {config.get('template') or 'embedded in GGUF'}",
        f"- Vision: {'loaded' if config.get('mmproj') else 'not loaded (text-only)'}",
        f"- Context: {config.get('context')}",
        f"- KV cache: {config.get('kv_cache')}",
        f"- MoE CPU offload: {config.get('n_cpu_moe')} layers",
        f"- Load / lazy mode: {config.get('load_mode')} / {config.get('lazy_mode')}",
        f"- Speculative decoding: {config.get('speculative')} "
        f"(n-max {config.get('spec_draft_n_max')})",
        f"- Reasoning effort default: {config.get('reasoning_effort_default')}",
        f"- Sampling: {config.get('sampling')}",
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
    for name, t in tests.items():
        if name != "plain" and not name.startswith("thinking_"):
            continue
        lines.append(
            f"- {name}: ok={t.get('ok')} effort={t.get('requested', {}).get('effort')} "
            f"latency={t.get('latency_s')}s "
            f"completion_tokens={t.get('usage', {}).get('completion_tokens')} "
            f"reasoning_chars={t.get('reasoning_chars')} "
            f"finish_reason={t.get('finish_reason')}")
    lines += [
        "",
        "## Prefill and long context",
        "",
        f"- 3.6 KB prompt: latency={prefill.get('latency_s')}s, "
        f"prompt_tokens={prefill.get('usage', {}).get('prompt_tokens')}",
        f"- ~12K-token retrieval: {'PASS' if long_context.get('found') else 'FAIL'} "
        f"(prompt_tokens={long_context.get('usage', {}).get('prompt_tokens')}, "
        f"latency={long_context.get('latency_s')}s)",
        f"- ~12K-token prefill: latency={long_prefill.get('latency_s')}s, "
        f"prompt_tokens={long_prefill.get('usage', {}).get('prompt_tokens')}",
        "",
        "## Implications adopted by the harness",
        "",
        ("- Native tool calls are primary; the Qwen XML fallback parsed the "
         "probe response."
         if xml.get("fallback_parsed") else
         "- Native tool calls are required: the Qwen XML fallback did not "
         "parse this model's output in the probe."),
        f"- Sessions trim to the configured prompt budget within the "
        f"{config.get('context')}-token server context; the retrieval result above "
        "is the evidence that the context is usable, not the allocation itself.",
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
