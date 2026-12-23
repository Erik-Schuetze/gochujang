# Model capabilities (measured)

Generated: 2026-12-05T00:23:15+00:00

This file records what the installed stack actually did, not what the model
card claims. Re-run `gochujang probe` after any binary/model/template change.

## Server

- Alias: qwen4-35b-a3b
- Model: ~/scratch/miso-models/qwen4-35b-a3b-ud-q8k-xl/Qwen4-35B-A3B-UD-Q8_K_XL-00001-of-00002.gguf
- MTP draft model: ~/scratch/miso-models/qwen4-35b-a3b-ud-q8k-xl/mtp-Qwen4-35B-A3B-Q8_0.gguf
- Chat template: embedded in GGUF
- Vision: not loaded (text-only)
- Context: 32768
- KV cache: f16
- MoE CPU offload: 24 layers
- Load / lazy mode: mmap / auto
- Speculative decoding: True (n-max 3)
- Reasoning effort default: high
- Sampling: {'min_p': 0.0, 'plain_min_p': 0.0, 'plain_presence_penalty': 1.5, 'plain_temperature': 0.7, 'plain_top_k': 20, 'plain_top_p': 0.8, 'presence_penalty': 0.0, 'temperature': 1.0, 'top_k': 20, 'top_p': 0.95}
- VRAM during probe: {'after_mib': 22753.1, 'before_mib': 22580.4, 'headroom_mib': 1806.9, 'total_mib': 24560.0}

## Tool calling

- Native tool call: PASS
  - calls: [{'arguments': '{"value":42}', 'name': 'submit_test', 'parsed': {'value': 42}}]
- Forced tool choice: PASS
  - calls: [{'arguments': '{"value":7}', 'name': 'submit_test', 'parsed': {'value': 7}}]
- XML fallback parser: FAIL
  - parsed: []

## Thinking modes

- plain: ok=True effort=off latency=0.56s completion_tokens=2 reasoning_chars=0 finish_reason=stop
- thinking_high: ok=True effort=high latency=0.98s completion_tokens=17 reasoning_chars=14 finish_reason=stop
- thinking_low: ok=True effort=low latency=0.82s completion_tokens=9 reasoning_chars=4 finish_reason=stop
- thinking_xhigh: ok=True effort=xhigh latency=0.98s completion_tokens=17 reasoning_chars=14 finish_reason=stop

## Prefill and long context

- 3.6 KB prompt: latency=4.27s, prompt_tokens=837
- ~12K-token retrieval: PASS (prompt_tokens=10070, latency=49.72s)
- ~12K-token prefill: latency=39.25s, prompt_tokens=8446

## Implications adopted by the harness

- Native tool calls are required: the Qwen XML fallback did not parse this model's output in the probe.
- Sessions trim to the configured prompt budget within the 32768-token server context; the retrieval result above is the evidence that the context is usable, not the allocation itself.
- Do not resend reasoning traces: `preserve_thinking=false` for older turns.
- Treat these as measurements of this build on this machine, not permanent claims.

## Caveats

- Same-model self-evaluation is not independent evidence.
- GPU timing is not bit-reproducible; deterministic experiment code is.
- A failed call here is a finding about the installed stack, not a model-card fact.
