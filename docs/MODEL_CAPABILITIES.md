# Model capabilities (measured)

Generated: 2026-12-03T16:01:02+00:00

This file records what the installed stack actually did, not what the model
card claims. Re-run `gochu probe` after any binary/model/template change.

## Server

- Context: 32768
- KV cache: q8_0
- Speculative decoding: True
- Vision: not loaded (text-only server)
- VRAM during probe: {'before_mib': 18790.2, 'after_mib': 18865.6}

## Tool calling

- Native tool call: PASS
  - calls: [{'name': 'submit_test', 'arguments': '{"value":42}', 'parsed': {'value': 42}}]
- Forced tool choice: PASS
  - calls: [{'name': 'submit_test', 'arguments': '{"value":7}', 'parsed': {'value': 7}}]
- `tool_choice="required"`: PASS (live check 2026-12-03, build 11856)
  - with `thinking=True` and a 512-token cap: `world_list`
  - with `thinking=False` and a 512-token cap: `world_list`
  - used by the loop after a text-only turn; the recovery call disables thinking
    so reasoning cannot consume the whole cap before the tool call is emitted
- XML fallback parser: PASS
  - parsed: [{'name': 'submit_test', 'parsed': {'value': 7}}]

## Thinking modes

- plain: ok=True latency=0.49s completion_tokens=2 reasoning_chars=0
- thinking_low: ok=True latency=1.1s completion_tokens=57 reasoning_chars=85
- thinking_medium: ok=True latency=0.93s completion_tokens=57 reasoning_chars=85
- thinking_xhigh: ok=True latency=1.1s completion_tokens=52 reasoning_chars=135

## Prefill

- 3.6 KB prompt: latency=1.5s, prompt_tokens=826

## Implications adopted by the harness

- Use native tool calls when available; fall back to the Qwen XML parser.
- Keep sessions at 2-3 model calls per cycle and 32K context until measurements
  justify larger settings.
- Do not resend reasoning traces: `preserve_thinking=false` for older turns.
- Treat these as measurements of this build on this machine, not permanent claims.

## Caveats

- Same-model self-evaluation is not independent evidence.
- GPU timing is not bit-reproducible; deterministic experiment code is.
- A failed call here is a finding about the installed stack, not a model-card fact.
