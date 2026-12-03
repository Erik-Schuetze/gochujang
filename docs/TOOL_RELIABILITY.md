# Tool reliability (measured on the installed stack)

## 2026-12-03 — malformed tool-call JSON on a long inline code argument

Session `S-9a646099bfc6d0d3` ended in `model_error` after llama-server returned:

```text
HTTP 500: Failed to parse tool call arguments as JSON:
json.exception.parse_error.101 ... invalid string: missing closing quote;
last read: '"\nimport numpy as np\ndata = [\n (0,0,-0.1670, ...
```

The model was sending a multi-line Python program as a single tool argument.
A preceding malformed call had been parsed by the adapter as `{"_raw": ...}` and
the harness then ran an empty snippet, silently producing no output. That was a
harness validation bug as much as a model-serialization failure.

### Fixes applied

1. `ToolCall.parse_error` is set when arguments are not valid JSON.
2. The loop rejects such calls and returns a repair instruction; it does not
   execute a `_raw` payload.
3. `SessionTools.dispatch` rejects `{"_raw": ...}` defensively.
4. A model HTTP error whose message indicates tool-call parsing gets up to two
   repair retries with a prompt that says not to resend the payload.
5. Long code can be written in chunks: `fs_write(append=true)` then
   `python_run(path=...)`; experiments can be frozen with
   `experiment_propose(code_path=...)`.
6. Empty `python_run`/`shell_run` code is rejected rather than run.

### What this is and is not

This is a measured limitation of the installed model/runtime pair on this task,
not a research result about the synthetic world. It should be included in the
self-model as a tool-reliability failure mode. The real failure rate should be
measured across sessions; two repairs per session is a provisional policy, not
an established optimum.
