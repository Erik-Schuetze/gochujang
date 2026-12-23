"""Sampling payloads for thinking and non-thinking turns."""

from __future__ import annotations

import copy
import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import _bootstrap  # noqa: F401
from gochujang.backend import LlamaBackend
from gochujang.config import DEFAULTS


class _Handler(BaseHTTPRequestHandler):
    body: dict = {}

    def do_POST(self) -> None:  # noqa: N802 - stdlib handler name
        length = int(self.headers.get("Content-Length", 0))
        type(self).body = json.loads(self.rfile.read(length))
        payload = (
            b'data: {"choices":[{"delta":{"content":"ok"},'
            b'"finish_reason":"stop"}],"usage":{"completion_tokens":1}}\n\n'
            b'data: [DONE]\n\n'
        )
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args) -> None:
        pass


class SamplingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def backend(self, **over) -> LlamaBackend:
        cfg = copy.deepcopy(DEFAULTS["model"])
        cfg.update(over)
        return LlamaBackend("127.0.0.1", self.port, "qwen4-35b-a3b", cfg=cfg)

    def chat(self, backend: LlamaBackend, **kw):
        return backend.chat([{"role": "user", "content": "hi"}], **kw)

    def test_thinking_payload_uses_model_card_values(self) -> None:
        result = self.chat(self.backend(), thinking=True, effort="high")
        body = _Handler.body
        self.assertEqual(result.content, "ok")
        self.assertEqual(body["model"], "qwen4-35b-a3b")
        self.assertEqual(body["temperature"], 1.0)
        self.assertEqual(body["top_p"], 0.95)
        self.assertEqual(body["top_k"], 20)
        self.assertEqual(body["presence_penalty"], 0.0)
        self.assertEqual(body["chat_template_kwargs"]["enable_thinking"], True)
        self.assertEqual(body["chat_template_kwargs"]["reasoning_effort"], "high")
        self.assertFalse(body["chat_template_kwargs"]["preserve_thinking"])

    def test_plain_payload_uses_plain_sampling_and_overrides_server_effort(self) -> None:
        self.chat(self.backend(), thinking=False, effort="high")
        body = _Handler.body
        self.assertEqual(body["temperature"], 0.7)
        self.assertEqual(body["top_p"], 0.80)
        self.assertEqual(body["top_k"], 20)
        self.assertEqual(body["presence_penalty"], 1.5)
        self.assertEqual(body["chat_template_kwargs"]["enable_thinking"], False)
        # A server-level ``--reasoning-effort high`` otherwise conflicts with
        # enable_thinking=false in the Qwen4 template.
        self.assertEqual(body["chat_template_kwargs"]["reasoning_effort"], "off")

    def test_qwen38_plain_payload_omits_unsupported_off_effort(self) -> None:
        backend = self.backend(reasoning_effort="medium",
                               non_thinking_effort="")
        self.chat(backend, thinking=False, effort="medium")
        body = _Handler.body
        self.assertEqual(body["chat_template_kwargs"]["enable_thinking"], False)
        self.assertNotIn("reasoning_effort", body["chat_template_kwargs"])

    def test_explicit_temperature_overrides_both_modes(self) -> None:
        self.chat(self.backend(), thinking=True, temperature=0.2)
        self.assertEqual(_Handler.body["temperature"], 0.2)
        self.chat(self.backend(), thinking=False, temperature=0.3)
        self.assertEqual(_Handler.body["temperature"], 0.3)

    def test_plain_keys_fall_back_to_thinking_keys_when_absent(self) -> None:
        cfg = {key: value for key, value in DEFAULTS["model"].items()
               if not key.startswith("plain_")}
        backend = LlamaBackend("127.0.0.1", self.port, "qwen4-35b-a3b", cfg=cfg)
        self.chat(backend, thinking=False)
        body = _Handler.body
        self.assertEqual(body["temperature"], 1.0)
        self.assertEqual(body["top_p"], 0.95)
        self.assertEqual(body["presence_penalty"], 0.0)


if __name__ == "__main__":
    unittest.main()
