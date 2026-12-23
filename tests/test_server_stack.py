"""Qwen4 launch stack: argv, shard sizing, provenance, and preflight rules."""

from __future__ import annotations

import copy
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import _bootstrap  # noqa: F401
from gochujang.config import DEFAULTS
from gochujang.server import (ServerError, ServerManager, configured_path,
                          model_files)


class ServerStackTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        (self.dir / "server").mkdir()
        (self.dir / "logs").mkdir()
        self.paths = SimpleNamespace(server_dir=self.dir / "server",
                                     logs=self.dir / "logs")
        self.binary = self._file("llama-server", 8)
        self.binary.chmod(0o755)
        self.model = self._file("Model-00001-of-00002.gguf", 10)
        self.shard2 = self._file("Model-00002-of-00002.gguf", 20)
        self.draft = self._file("mtp.gguf", 5)
        self.template = self._file("custom.jinja", 3)

    def tearDown(self):
        self.tmp.cleanup()

    def _file(self, name: str, size: int = 8) -> Path:
        path = self.dir / name
        path.write_bytes(b"x" * size)
        return path

    def cfg(self, **over) -> dict:
        cfg = copy.deepcopy(DEFAULTS["server"])
        cfg.update({
            "binary": str(self.binary),
            "model": str(self.model),
            "model_size_bytes": 0,
            "draft_model": str(self.draft),
            "draft_model_size_bytes": 0,
            "mmproj": "",
            "template": "",
        })
        cfg.update(over)
        return cfg

    def argv(self, **over) -> list[str]:
        return ServerManager(self.paths, self.cfg(**over)).build_argv()

    def test_default_argv_is_the_qwen4_recipe(self) -> None:
        argv = self.argv()
        self.assertEqual(argv[0], str(self.binary))
        self.assertIn("--no-mmproj", argv)
        self.assertNotIn("--chat-template-file", argv)
        self.assertEqual(argv[argv.index("--alias") + 1], "qwen4-35b-a3b")
        self.assertEqual(argv[argv.index("--reasoning-effort") + 1], "high")
        self.assertEqual(argv[argv.index("--cache-type-k") + 1], "f16")
        self.assertEqual(argv[argv.index("--cache-type-v") + 1], "f16")
        self.assertEqual(argv[argv.index("--load-mode") + 1], "mmap")
        self.assertEqual(argv[argv.index("--lazy-mode") + 1], "auto")
        self.assertEqual(argv[argv.index("--n-cpu-moe") + 1], "24")
        self.assertEqual(argv[argv.index("--spec-draft-model") + 1], str(self.draft))
        self.assertEqual(argv[argv.index("--spec-type") + 1], "draft-mtp")
        self.assertEqual(argv[argv.index("--spec-draft-n-max") + 1], "3")
        self.assertIn("--metrics", argv)

    def test_rollback_argv_uses_a_template_and_no_sidecar(self) -> None:
        argv = self.argv(template=str(self.template), draft_model="",
                         n_cpu_moe=0, load_mode="", lazy_mode="")
        self.assertEqual(argv[argv.index("--chat-template-file") + 1],
                         str(self.template))
        self.assertNotIn("--spec-draft-model", argv)
        self.assertIn("--spec-type", argv)
        self.assertNotIn("--n-cpu-moe", argv)
        self.assertNotIn("--load-mode", argv)
        self.assertNotIn("--lazy-mode", argv)

    def test_configured_missing_draft_raises(self) -> None:
        with self.assertRaises(ServerError):
            self.argv(draft_model=str(self.dir / "absent.gguf"))

    def test_configured_missing_template_raises(self) -> None:
        with self.assertRaises(ServerError):
            self.argv(template=str(self.dir / "absent.jinja"))

    def test_configured_missing_mmproj_raises(self) -> None:
        with self.assertRaises(ServerError):
            self.argv(mmproj=str(self.dir / "absent.gguf"))

    def test_lazy_mode_requires_mmap(self) -> None:
        with self.assertRaises(ServerError):
            self.argv(load_mode="none", lazy_mode="auto")

    def test_blank_optional_paths_are_none_not_dot(self) -> None:
        self.assertIsNone(configured_path(self.cfg(), "template"))
        self.assertIsNone(configured_path(self.cfg(), "mmproj"))
        manager = ServerManager(self.paths, self.cfg(template="", mmproj="",
                                                     draft_model=""))
        provenance = manager.provenance()
        self.assertIsNone(provenance["template"])
        self.assertIsNone(provenance["mmproj"])
        self.assertIsNone(provenance["draft_model"])
        self.assertIsNone(provenance["template_sha256"])
        self.assertEqual(provenance["alias"], "qwen4-35b-a3b")

    def test_provenance_records_moe_and_speculation(self) -> None:
        provenance = ServerManager(self.paths, self.cfg()).provenance()
        self.assertEqual(provenance["n_cpu_moe"], 24)
        self.assertEqual(provenance["load_mode"], "mmap")
        self.assertEqual(provenance["lazy_mode"], "auto")
        self.assertEqual(provenance["spec_draft_n_max"], 3)
        self.assertEqual(len(provenance["model_shards"]), 1)

    def test_model_shards_expand_and_check_sizes(self) -> None:
        cfg = self.cfg(model_size_bytes=[10, 20])
        files = model_files(cfg)
        self.assertEqual([path for path, _ in files], [self.model, self.shard2])
        self.assertEqual([size for _, size in files], [10, 20])

    def test_shard_count_mismatch_raises(self) -> None:
        with self.assertRaises(ServerError):
            model_files(self.cfg(model_size_bytes=[10]))

    def test_single_file_size_is_accepted(self) -> None:
        single = self._file("single.gguf", 10)
        files = model_files(self.cfg(model=str(single), model_size_bytes=10))
        self.assertEqual(files, [(single, 10)])


if __name__ == "__main__":
    unittest.main()
