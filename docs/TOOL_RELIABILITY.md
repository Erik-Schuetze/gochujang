# Tool reliability (measured on the installed stack)

## 2026-12-03 — text-only turns and oversized tool arguments (Beyond Competence slice)

Two new failure modes were measured on the real 27B after the first three
sessions:

- `S-3bbf1fe7cd36b6d0` ended `text_only` after two model turns and 5,120
  completion tokens with **zero tool calls**. The model's reasoning consumed the
  1,024-token forced retry before it could emit a tool call.
- `S-35ed56e2050bf9e8` ended `model_error` after the model tried to write a
  multi-KB Python payload containing transcribed observation tables. The server
  rejected the tool-call JSON on three consecutive attempts; the repair prompt
  did not stop the resend.

Fixes applied (not yet re-measured in a clean run):

1. The forced retry after a text-only turn now sets `thinking=False`, so the
   model emits the tool call instead of spending the cap on reasoning. Verified
   directly: `tool_choice="required"` + `thinking=False` returned `world_list`
   in 15 completion tokens.
2. The fallback episode preserves the model's last few content/reasoning
   excerpts and now skips `chat_error` rows when selecting them.
3. The harness writes `/lab/in/observations.json` (non-held-out, non-mock rows)
   at session start, so the model does not need to transcribe a data table into
   a tool argument.
4. The repair prompt, parse-error result and `_raw` rejection now name that file,
   state the ~2 KB argument limit, and forbid resending the payload.

The model can still ignore all four, as it did in `S-35ed...`. This remains a
measured limitation of the installed model/runtime pair on long inline payloads.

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
