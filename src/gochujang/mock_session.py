"""Deterministic scripted session for plumbing tests and `gochujang run --mock`.

This is not a demonstration of curiosity.  It exercises the state machine:
observation -> exploratory question -> theory/prediction -> held-out observation
-> frozen experiment -> artifact -> checkpoint -> finish.
"""

from __future__ import annotations

import json
from typing import Any

EXPERIMENT_CODE = r'''
import json
points = [(-0.8, -0.8), (0.8, 0.8), (-0.8, 0.8), (0.8, -0.8), (0.0, 0.0)]
values = [round(x * 1.1 - y * 0.6, 4) for x, y in points]
spread = max(values) - min(values)
result = {"mae": 0.0, "n": len(points), "spread": round(spread, 4),
          "values": values}
with open("result.json", "w") as fh:
    json.dump(result, fh)
with open("summary.json", "w") as fh:
    json.dump({"note": "deterministic plumbing check; not a substantive finding",
               "result": result}, fh, indent=2)
print(json.dumps(result))
'''


def _results(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for m in messages:
        if m.get("role") != "tool":
            continue
        try:
            data = json.loads(m.get("content", "{}"))
            if isinstance(data, dict):
                out.append(data)
        except ValueError:
            continue
    return out


def _last(messages: list[dict[str, Any]]) -> dict[str, Any]:
    results = _results(messages)
    return results[-1] if results else {}


def _find(messages: list[dict[str, Any]], key: str) -> Any:
    for data in reversed(_results(messages)):
        if key in data:
            return data[key]
    return None


def demo_responses() -> list[Any]:
    def turn_observe(messages, tools):
        return {"tool_calls": [
            {"name": "world_list", "arguments": {}},
            {"name": "world_observe", "arguments": {
                "world": "synthetic", "action": "probe", "params": {"x": 0.6, "y": -0.2}}},
            {"name": "world_observe", "arguments": {
                "world": "synthetic", "action": "probe", "params": {"x": -0.4, "y": 0.5}}},
        ]}

    def turn_question(messages, tools):
        return {"tool_calls": [{"name": "research_question", "arguments": {
            "text": "How does the synthetic response depend on the probe coordinates?",
            "kind": "exploratory", "estimated_cost": 1.0}}]}

    def turn_theory(messages, tools):
        qid = _find(messages, "question_id")
        return {"tool_calls": [{"name": "research_theory", "arguments": {
            "question_id": qid,
            "statement": "The synthetic response is approximately linear in (x,y), "
                         "with a moderate positive coefficient on y1.",
            "mechanism": "A hidden affine map plus centered noise.",
            "confidence": 0.4,
            "predictions": [{
                "target": {"kind": "observation", "world": "synthetic", "action": "probe",
                           "params": {"x": 0.1, "y": 0.1}, "feature": "y1"},
                "expected": {"kind": "numeric", "value": 0.0},
                "tolerance": 1.0,
            }],
        }}]}

    def turn_heldout(messages, tools):
        return {"tool_calls": [{"name": "world_observe", "arguments": {
            "world": "synthetic", "action": "probe", "params": {"x": 0.1, "y": 0.1}}}]}

    def turn_propose(messages, tools):
        qid = _find(messages, "question_id")
        return {"tool_calls": [{"name": "experiment_propose", "arguments": {
            "title": "Deterministic plumbing check",
            "mode": "exploratory",
            "question_id": qid,
            "protocol": "Compute a bounded numeric summary and write result.json.",
            "criteria": [{"name": "has_values", "metric": "n", "op": ">=", "value": 3}],
            "code": EXPERIMENT_CODE,
        }}]}

    def turn_run(messages, tools):
        eid = _find(messages, "experiment_id")
        return {"tool_calls": [{"name": "experiment_run",
                                "arguments": {"experiment_id": eid}}]}

    def turn_checkpoint(messages, tools):
        eid = _find(messages, "experiment_id")
        return {"tool_calls": [{"name": "checkpoint", "arguments": {
            "title": "Mock loop: synthetic probe and plumbing check",
            "summary": "Observed the synthetic world, recorded an exploratory question, "
                       "pre-registered and resolved one prediction, and ran a frozen "
                       "deterministic experiment. This run tests the harness, not curiosity.",
            "outcome": "plumbing-validated",
            "tags": ["mock", "harness-test"],
            "next_steps": "Inspect the experiment result and decide whether the linear "
                          "hypothesis deserves a real fit.",
            "artifact_ids": []}}]}

    def turn_finish(messages, tools):
        return {"tool_calls": [{"name": "finish", "arguments": {
            "reason": "mock session complete"}}]}

    return [turn_observe, turn_question, turn_theory, turn_heldout, turn_propose,
            turn_run, turn_checkpoint, turn_finish]
