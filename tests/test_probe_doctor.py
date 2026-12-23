"""Probe document generation and blank-aware doctor checks."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import _bootstrap  # noqa: F401
from gochujang.config import load as load_config
from gochujang.doctor import run_doctor
from gochujang.probe import NEEDLE, _write_doc, long_context_prompt

from helpers import make_paths


class ProbeDocTests(unittest.TestCase):
    def test_long_context_prompt_buries_the_needle(self) -> None:
        text = long_context_prompt()
        self.assertIn(NEEDLE, text)
        self.assertGreater(len(text), 40000)
        self.assertNotIn(NEEDLE, long_context_prompt(needle=None))

    def test_write_doc_is_driven_by_measurements(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = SimpleNamespace(docs=Path(tmp))
            probe = {
                "generated_at": "2026-12-04T00:00:00+00:00",
                "config": {
                    "alias": "qwen4-35b-a3b",
                    "model": "/models/qwen4.gguf",
                    "draft_model": "/models/mtp.gguf",
                    "template": None,
                    "mmproj": None,
                    "context": 32768,
                    "kv_cache": "f16",
                    "n_cpu_moe": 22,
                    "load_mode": "mmap",
                    "lazy_mode": "auto",
                    "speculative": True,
                    "spec_draft_n_max": 3,
                    "reasoning_effort_default": "high",
                    "probe_efforts": ["low", "high", "xhigh"],
                    "sampling": {"temperature": 1.0},
                },
                "vram": {"before_mib": 1, "after_mib": 2,
                         "total_mib": 3, "headroom_mib": 1},
                "tests": {
                    "plain": {"ok": True, "requested": {"effort": "off"}},
                    "thinking_low": {"ok": True, "requested": {"effort": "low"},
                                     "finish_reason": "stop"},
                    "thinking_high": {"ok": True, "requested": {"effort": "high"},
                                      "finish_reason": "stop"},
                    "thinking_xhigh": {"ok": True, "requested": {"effort": "xhigh"},
                                       "finish_reason": "stop"},
                    "long_context": {"found": True,
                                     "usage": {"prompt_tokens": 12000},
                                     "latency_s": 1.0},
                    "long_prefill": {"latency_s": 2.0,
                                     "usage": {"prompt_tokens": 12000}},
                },
            }
            _write_doc(paths, probe)
            doc = (paths.docs / "MODEL_CAPABILITIES.md").read_text()
        self.assertIn("thinking_high", doc)
        self.assertIn("thinking_xhigh", doc)
        self.assertNotIn("thinking_medium", doc)
        self.assertIn("~12K-token retrieval: PASS", doc)
        self.assertIn("Chat template: embedded in GGUF", doc)
        self.assertIn("Vision: not loaded", doc)


class DoctorStackTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.paths = make_paths(self.tmp.name)
        self.binary = self.paths.root / "llama-server"
        self.binary.write_bytes(b"x")
        self.binary.chmod(0o755)
        self.model = self.paths.root / "model.gguf"
        self.model.write_bytes(b"x" * 10)

    def tearDown(self):
        self.tmp.cleanup()

    def config(self, **server) -> None:
        values = {
            "binary": str(self.binary),
            "model": str(self.model),
            "model_size_bytes": 10,
            "draft_model": "",
            "mmproj": "",
            "template": "",
            "alias": "qwen4-35b-a3b",
            "context": 32768,
            "port": 65533,
        }
        values.update(server)
        lines = ["[server]"]
        for key, value in values.items():
            if isinstance(value, str):
                lines.append(f'{key} = "{value}"')
            else:
                lines.append(f"{key} = {value}")
        (self.paths.config / "gochujang.toml").write_text("\n".join(lines) + "\n")

    def doctor(self):
        cfg = load_config(self.paths)
        return run_doctor(self.paths, cfg, include_network=False,
                          include_sandbox=False)

    @staticmethod
    def check(result: dict, name: str) -> dict:
        return next(item for item in result["checks"] if item["name"] == name)

    def test_blank_optional_paths_are_reported_as_unset(self) -> None:
        self.config()
        result = self.doctor()
        self.assertEqual(self.check(result, "model")["ok"], True)
        template = self.check(result, "template")
        self.assertEqual(template["detail"], "embedded in GGUF (no override)")
        self.assertEqual(self.check(result, "mmproj")["detail"],
                         "not loaded (text-only)")
        self.assertIn("not configured", self.check(result, "draft_model")["detail"])
        self.assertEqual(self.check(result, "context_budget")["ok"], True)

    def test_model_size_mismatch_fails_the_check(self) -> None:
        self.config(model_size_bytes=11)
        result = self.doctor()
        model = self.check(result, "model")
        self.assertFalse(model["ok"])
        self.assertEqual(model["detail"][0]["size"], 10)
        self.assertEqual(model["detail"][0]["expected"], 11)


if __name__ == "__main__":
    unittest.main()
