from __future__ import annotations

import os
import signal
import stat
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import _bootstrap  # noqa: F401
from helpers import make_paths

from gochujang import sandbox

PY = "/usr/bin/python3"


class CaptureReadSafetyTests(unittest.TestCase):
    """The harness must never follow a model-planted output path."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_symlink_to_host_file_is_rejected_without_reading_it(self):
        host = self.root / "host.txt"
        host.write_text("HOST-SECRET")
        link = self.root / "stdout.txt"
        os.symlink(host, link)

        text, truncated = sandbox._read_capped(link, 4096)

        self.assertEqual(text, "")
        self.assertFalse(truncated)
        self.assertEqual(host.read_text(), "HOST-SECRET")

    def test_symlink_to_proc_environ_is_rejected(self):
        link = self.root / "stdout.txt"
        os.symlink("/proc/self/environ", link)
        with mock.patch.dict(os.environ, {"GOCHUJANG_SECRET_SENTINEL": "do-not-leak"}):
            text, _truncated = sandbox._read_capped(link, 65536)
        self.assertEqual(text, "")
        self.assertNotIn("do-not-leak", text)

    def test_fifo_is_rejected_without_blocking(self):
        fifo = self.root / "stdout.txt"
        os.mkfifo(fifo)
        started = time.monotonic()
        text, truncated = sandbox._read_capped(fifo, 4096)
        self.assertLess(time.monotonic() - started, 2.0)
        self.assertEqual(text, "")
        self.assertFalse(truncated)

    def test_device_is_rejected(self):
        text, truncated = sandbox._read_capped(Path("/dev/zero"), 16)
        self.assertEqual(text, "")
        self.assertFalse(truncated)

    def test_regular_file_is_read_and_truncation_reported(self):
        path = self.root / "stdout.txt"
        path.write_text("abcdef")
        self.assertEqual(sandbox._read_capped(path, 3), ("abc", True))
        self.assertEqual(sandbox._read_capped(path, 100), ("abcdef", False))

    def test_shared_timeout_helper_rejects_non_finite_and_clamps(self):
        for bad in (float("nan"), float("inf"), float("-inf"), 0, -1):
            with self.subTest(value=bad):
                with self.assertRaises(ValueError):
                    sandbox.resolve_timeout(bad, default=1.0, maximum=5.0)
        self.assertEqual(sandbox.resolve_timeout(1e9, default=1.0, maximum=5.0), 5.0)
        self.assertEqual(sandbox.resolve_timeout(None, default=3.0, maximum=5.0), 3.0)

    def test_run_rejects_non_finite_timeout_before_spawning(self):
        cfg = {"enabled": True, "wall_s": 5, "output_bytes": 1024}
        for bad in (float("nan"), float("inf"), 0, -1):
            with self.subTest(value=bad):
                with self.assertRaises(sandbox.SandboxError):
                    sandbox.run([PY, "-I", "-c", "print(1)"], lab=self.root,
                                cfg=cfg, timeout_s=bad)


def _cgroup_available() -> bool:
    return sandbox._systemd_scope_available()


class DiskBudgetTests(unittest.TestCase):
    """Dynamic per-run growth caps (no sandbox execution required)."""

    def test_static_budget_is_used_without_a_dynamic_cap(self):
        self.assertEqual(sandbox._disk_budget_bytes({"dir_mib": 200}),
                         200 * sandbox.MIB)
        self.assertIsNone(sandbox._disk_budget_bytes({"dir_mib": 0}))
        self.assertIsNone(sandbox._disk_budget_bytes({}))

    def test_dynamic_cap_narrows_static_budget_and_handles_zero(self):
        cfg = {"dir_mib": 200}
        with sandbox.growth_cap(12345):
            self.assertEqual(sandbox._disk_budget_bytes(cfg), 12345)
        with sandbox.growth_cap(sandbox.MIB * 400):
            # A dynamic cap never widens the configured static bound.
            self.assertEqual(sandbox._disk_budget_bytes(cfg), 200 * sandbox.MIB)
        with sandbox.growth_cap(0):
            # Zero means "no growth allowed", not "check disabled".
            self.assertEqual(sandbox._disk_budget_bytes(cfg), 0)
            self.assertEqual(sandbox._disk_budget_bytes({"dir_mib": 0}), 0)
        # The override does not leak past the context.
        self.assertEqual(sandbox._disk_budget_bytes(cfg), 200 * sandbox.MIB)
        self.assertIsNone(sandbox._disk_budget_bytes({"dir_mib": 0}))

    def test_nested_caps_are_restored(self):
        cfg = {"dir_mib": 200}
        with sandbox.growth_cap(5000):
            with sandbox.growth_cap(2000):
                self.assertEqual(sandbox._disk_budget_bytes(cfg), 2000)
            self.assertEqual(sandbox._disk_budget_bytes(cfg), 5000)

    def test_disk_usage_counts_normal_nested_files(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "a").mkdir()
            (root / "a" / "b.bin").write_bytes(b"x" * 4096)
            (root / "c.bin").write_bytes(b"y" * 2048)
            # Directory metadata (its own st_size) is charged too.
            expected = 6144 + os.lstat(root / "a").st_size
            self.assertEqual(sandbox.disk_usage_bytes(root), expected)

    def test_disk_usage_counts_zero_byte_files(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "nested").mkdir()
            (root / "nested" / "empty1").write_bytes(b"")
            (root / "nested" / "empty2").write_bytes(b"")
            (root / "sized.bin").write_bytes(b"x" * 100)
            expected_bytes = 100 + os.lstat(root / "nested").st_size
            # nested/ plus its two empty files and sized.bin.
            self.assertEqual(sandbox.disk_usage(root), (expected_bytes, 4))

    def test_disk_usage_counts_directories_and_symlinks(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "d").mkdir()
            (root / "d" / "file.bin").write_bytes(b"abc")
            os.symlink("/etc/passwd", root / "link")
            expected_bytes = (
                3 + os.lstat(root / "d").st_size
                + os.lstat(root / "link").st_size)
            # d/ (entry), d/file.bin (entry), link (entry; not followed).
            self.assertEqual(sandbox.disk_usage(root), (expected_bytes, 3))

    def test_disk_usage_does_not_follow_symlinked_directory(self):
        with tempfile.TemporaryDirectory() as td, \
                tempfile.TemporaryDirectory() as target_td:
            root = Path(td)
            target = Path(target_td)
            (target / "outside.bin").write_bytes(b"x" * 8192)
            os.symlink(target, root / "link-dir")
            expected = os.lstat(root / "link-dir").st_size
            self.assertEqual(sandbox.disk_usage(root), (expected, 1),
                             "a symlinked directory is one entry, not its target")

    def test_file_budget_resolution_and_dynamic_narrowing(self):
        self.assertIsNone(sandbox._file_budget_count({}))
        self.assertIsNone(sandbox._file_budget_count({"max_files": 0}))
        self.assertEqual(sandbox._file_budget_count({"max_files": 10}), 10)
        with sandbox.growth_cap(None, 5):
            # A dynamic session cap narrows but never widens the static bound.
            self.assertEqual(sandbox._file_budget_count({"max_files": 10}), 5)
            self.assertEqual(sandbox._file_budget_count({"max_files": 0}), 5)
        with sandbox.growth_cap(None, 20):
            self.assertEqual(sandbox._file_budget_count({"max_files": 10}), 10)
        with sandbox.growth_cap(None, 0):
            # Zero means "no new files", not "check disabled".
            self.assertEqual(sandbox._file_budget_count({}), 0)
        self.assertIsNone(sandbox._file_budget_count({}),
                          "the dynamic cap must not leak past its context")

    def test_disk_usage_fails_closed_on_unreadable_directory(self):
        if os.geteuid() == 0:
            self.skipTest("root can read chmod-000 directories")
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            hidden = root / "hidden"
            hidden.mkdir()
            (hidden / "retained.bin").write_bytes(b"x" * (1024 * 1024))
            os.chmod(hidden, 0o000)
            try:
                with self.assertRaises(sandbox.DiskAuditError) as ctx:
                    sandbox.disk_usage_bytes(root)
                self.assertIn("hidden", str(ctx.exception))
            finally:
                os.chmod(hidden, 0o700)

    def test_disk_usage_fails_closed_on_special_entry(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            os.mkfifo(root / "pipe")
            with self.assertRaises(sandbox.DiskAuditError):
                sandbox.disk_usage_bytes(root)

    def test_disk_poll_interval_is_tight_and_configurable(self):
        self.assertEqual(sandbox._disk_poll_seconds({}),
                         sandbox.DEFAULT_DISK_POLL_S)
        self.assertLessEqual(sandbox.DEFAULT_DISK_POLL_S, 0.05)
        self.assertEqual(sandbox._disk_poll_seconds({"disk_poll_s": 0.02}), 0.02)
        # Invalid values fall back instead of disabling sampling.
        for bad in (0, -1, float("nan"), float("inf"), "nope"):
            self.assertEqual(sandbox._disk_poll_seconds({"disk_poll_s": bad}),
                             sandbox.DEFAULT_DISK_POLL_S)


@unittest.skipUnless(sandbox.available(), "bubblewrap is not installed")
@unittest.skipUnless(sandbox.resource is not None,
                     "kernel resource limits are not available on this platform")
class SandboxTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.paths = make_paths(self.tmp.name)
        self.cfg = {"enabled": True, "wall_s": 30, "wall_hard_s": 60,
                    "fsize_mib": 50, "tasks": 64, "output_bytes": 1024 * 1024,
                    "memory_mib": 512, "cpus": 2, "dir_mib": 0,
                    "python": PY}

    def tearDown(self):
        self.tmp.cleanup()

    # ------------------------------------------------------------- isolation
    def test_canaries(self):
        result = sandbox.canary(self.paths.lab, self.cfg)
        self.assertTrue(result["ok"], result)
        limits = result["limits"]
        self.assertIsNotNone(limits, result)
        for key in ("as", "cpu", "nproc", "fsize"):
            self.assertGreater(limits[key][0], 0, (key, limits))
        self.assertIsNone(result["limit_hit"], result)

    def test_timeout_kills_process(self):
        result = sandbox.run(
            [PY, "-I", "-c", "import time; time.sleep(5)"],
            lab=self.paths.lab, cfg=self.cfg, timeout_s=1)
        self.assertTrue(result.timed_out)
        self.assertEqual(result.limit_hit, "wall_timeout")
        self.assertLess(result.wall_time, 5)

    def test_stdout_replaced_by_symlink_cannot_redirect_capture(self):
        # Regression: experiment stdout used to live under the writable lab, so
        # the child could unlink it and symlink the harness environment (or a
        # host file) before the harness read it back.
        out_path = self.paths.lab / "captured.txt"
        host = self.paths.root / "host_secret.txt"
        host.write_text("HOST-SECRET")
        script = (
            "import os\n"
            "try: os.unlink('/lab/captured.txt')\n"
            "except OSError: pass\n"
            "os.symlink('/proc/self/environ', '/lab/captured.txt')\n"
            "print('child-output')\n")
        with mock.patch.dict(os.environ, {"GOCHUJANG_SECRET_SENTINEL": "do-not-leak"}):
            started = time.monotonic()
            result = sandbox.run(
                [PY, "-I", "-c", script], lab=self.paths.lab, cfg=self.cfg,
                timeout_s=10, stdout_path=out_path)
        self.assertLess(time.monotonic() - started, 10.0)
        self.assertIn("child-output", result.stdout)
        self.assertNotIn("do-not-leak", result.stdout)
        self.assertEqual(host.read_text(), "HOST-SECRET")
        # The mirror destination stays a symlink and was not written through.
        self.assertTrue(os.path.islink(out_path))

    def test_stdout_replaced_by_fifo_does_not_hang(self):
        out_path = self.paths.lab / "captured.txt"
        script = (
            "import os\n"
            "try: os.unlink('/lab/captured.txt')\n"
            "except OSError: pass\n"
            "os.mkfifo('/lab/captured.txt')\n"
            "print('child-output')\n")
        started = time.monotonic()
        result = sandbox.run(
            [PY, "-I", "-c", script], lab=self.paths.lab, cfg=self.cfg,
            timeout_s=10, stdout_path=out_path)
        self.assertLess(time.monotonic() - started, 10.0)
        self.assertIn("child-output", result.stdout)
        self.assertTrue(stat.S_ISFIFO(os.lstat(out_path).st_mode))

    def test_experiment_dir_read_only_lab_input(self):
        lab = self.paths.lab
        (lab / "data.txt").write_text("hello-lab")
        exp = self.paths.experiments_state / "EXP-test"
        exp.mkdir(parents=True)
        script = exp / "run.py"
        script.write_text(
            "import json\n"
            "data = open('/lab/input/data.txt').read()\n"
            "try:\n"
            "    open('/lab/input/escape.txt','w').write('x')\n"
            "    ro = False\n"
            "except OSError:\n"
            "    ro = True\n"
            "json.dump({'data': data, 'input_readonly': ro}, open('result.json','w'))\n"
            "print('done')\n"
        )
        result = sandbox.run([PY, "-I", "/lab/run.py"],
                             lab=exp, cfg=self.cfg, timeout_s=20,
                             extra_ro_binds=[(lab, "/lab/input")])
        self.assertEqual(result.exit_code, 0, result.stderr)
        payload = (exp / "result.json").read_text()
        self.assertIn("hello-lab", payload)
        self.assertIn('"input_readonly": true', payload)

    def test_output_is_capped(self):
        cfg = dict(self.cfg, output_bytes=1000)
        result = sandbox.run([PY, "-I", "-c", "print('x'*100000)"],
                             lab=self.paths.lab, cfg=cfg, timeout_s=20)
        self.assertTrue(result.truncated)
        self.assertLessEqual(len(result.stdout), 1000)

    # -------------------------------------------------------------- limits
    def test_limits_are_reported(self):
        result = sandbox.run([PY, "-I", "-c", "print('ok')"],
                             lab=self.paths.lab, cfg=self.cfg, timeout_s=10)
        self.assertEqual(result.exit_code, 0, result.stderr)
        self.assertIsNone(result.limit_hit)
        report = result.as_dict()
        self.assertEqual(report["limits"]["memory_bytes"], 512 * 1024 * 1024)
        self.assertEqual(report["limits"]["tasks"], 64)
        self.assertGreater(report["limits"]["cpu_seconds"], 0)
        self.assertGreater(report["limits"]["fsize_bytes"], 0)
        self.assertIn("memory_bytes", result.limits)

    def test_aggregate_containment_is_reported(self):
        result = sandbox.run([PY, "-I", "-c", "print('ok')"],
                             lab=self.paths.lab, cfg=self.cfg, timeout_s=10)
        expected = "cgroup" if _cgroup_available() else "per_process"
        self.assertEqual(result.aggregate_containment, expected)
        report = result.as_dict()
        self.assertEqual(report["aggregate_containment"], expected)
        self.assertIn("cgroup_unit", report)
        if expected == "cgroup":
            self.assertTrue(result.cgroup_unit.startswith("gochujang-sbx-"), result)
            self.assertEqual(report["cgroup_unit"], result.cgroup_unit)
        else:
            self.assertIsNone(result.cgroup_unit)

    def test_require_cgroup_fails_closed_when_unavailable(self):
        for cfg in (dict(self.cfg, require_cgroup=True),
                    dict(self.cfg, sandbox={"require_cgroup": True})):
            with mock.patch.object(sandbox, "_systemd_scope_available",
                                   return_value=False):
                with self.assertRaises(sandbox.SandboxError) as caught:
                    sandbox.run([PY, "-I", "-c", "print('must not run')"],
                                lab=self.paths.lab, cfg=cfg, timeout_s=10)
            self.assertIn("require_cgroup", str(caught.exception))

    def test_without_require_cgroup_per_process_mode_runs(self):
        with mock.patch.object(sandbox, "_systemd_scope_available",
                               return_value=False):
            result = sandbox.run([PY, "-I", "-c", "print('ok')"],
                                 lab=self.paths.lab, cfg=self.cfg, timeout_s=10)
        self.assertEqual(result.exit_code, 0, result.stderr)
        self.assertEqual(result.aggregate_containment, "per_process")
        self.assertIsNone(result.cgroup_unit)

    @unittest.skipUnless(_cgroup_available(), "cgroup delegation is unavailable")
    def test_aggregate_cgroup_oom_is_classified_memory(self):
        # Every child stays under the per-process RLIMIT_AS, but the sum exceeds
        # MemoryMax, so only the cgroup can stop it.  The systemd-run client
        # commonly observes SIGTERM, not SIGKILL; the scope Result is what tells
        # the truth.
        script = (
            "import os, sys, time\n"
            "kids = []\n"
            "for _ in range(4):\n"
            "    pid = os.fork()\n"
            "    if pid == 0:\n"
            "        try:\n"
            "            x = bytearray(200*1024*1024)\n"
            "            for i in range(0, len(x), 4096): x[i] = 1\n"
            "            time.sleep(10)\n"
            "        except BaseException as exc:\n"
            "            print('child', repr(exc), file=sys.stderr)\n"
            "        os._exit(0)\n"
            "    kids.append(pid)\n"
            "for pid in kids:\n"
            "    try: os.waitpid(pid, 0)\n"
            "    except OSError: pass\n"
        )
        cfg = dict(self.cfg, memory_mib=256)
        result = sandbox.run([PY, "-I", "-c", script], lab=self.paths.lab,
                             cfg=cfg, timeout_s=20)
        self.assertEqual(result.limit_hit, "memory", result)
        self.assertLess(result.wall_time, 15)
        self.assertTrue(result.cgroup_unit.startswith("gochujang-sbx-"))

    def test_numpy_import_succeeds_under_limits(self):
        cfg = dict(self.cfg, memory_mib=384)
        result = sandbox.run(
            [PY, "-I", "-c", "import numpy; print('numpy', numpy.__version__)"],
            lab=self.paths.lab, cfg=cfg, timeout_s=30)
        self.assertEqual(result.exit_code, 0, result.stderr)
        self.assertIn("numpy", result.stdout)
        self.assertIsNone(result.limit_hit)

    def test_memory_hog_is_limited(self):
        cfg = dict(self.cfg, memory_mib=256)
        result = sandbox.run(
            [PY, "-I", "-c", "x = bytearray(512*1024*1024); print(len(x))"],
            lab=self.paths.lab, cfg=cfg, timeout_s=10)
        self.assertEqual(result.limit_hit, "memory", result)
        self.assertNotEqual(result.exit_code, 0)
        self.assertLess(result.wall_time, 10)

    def test_fork_explosion_hits_process_limit(self):
        cfg = dict(self.cfg, tasks=24)
        script = (
            "import os, sys, time\n"
            "kids = []\n"
            "try:\n"
            "    for _ in range(100):\n"
            "        pid = os.fork()\n"
            "        if pid == 0:\n"
            "            time.sleep(5)\n"
            "            os._exit(0)\n"
            "        kids.append(pid)\n"
            "except OSError as exc:\n"
            "    print('fork-limit', repr(exc), file=sys.stderr)\n"
            "for pid in kids:\n"
            "    try: os.kill(pid, 9)\n"
            "    except OSError: pass\n"
            "for pid in kids:\n"
            "    try: os.waitpid(pid, 0)\n"
            "    except OSError: pass\n"
            "sys.exit(2)\n"
        )
        result = sandbox.run([PY, "-I", "-c", script], lab=self.paths.lab,
                             cfg=cfg, timeout_s=15)
        self.assertEqual(result.limit_hit, "tasks", result)
        self.assertIn("Resource temporarily unavailable", result.stderr)
        self.assertLess(result.wall_time, 10)

    def test_cpu_burn_hits_rlimit_cpu(self):
        cfg = dict(self.cfg, cpus=1, cpu_hard_s=1)
        result = sandbox.run([PY, "-I", "-c", "while True: pass"],
                             lab=self.paths.lab, cfg=cfg, timeout_s=15)
        self.assertEqual(result.limit_hit, "cpu", result)
        self.assertLess(result.wall_time, 8)

    def test_child_process_inherits_limits(self):
        cfg = dict(self.cfg, memory_mib=256)
        script = (
            "import os, sys\n"
            "pid = os.fork()\n"
            "if pid == 0:\n"
            "    try:\n"
            "        bytearray(512*1024*1024)\n"
            "    except MemoryError:\n"
            "        os._exit(0)\n"
            "    except Exception:\n"
            "        os._exit(2)\n"
            "    os._exit(3)\n"
            "_, status = os.waitpid(pid, 0)\n"
            "ok = os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0\n"
            "print('child-limited' if ok else 'child-open')\n"
            "sys.exit(0 if ok else 9)\n"
        )
        result = sandbox.run([PY, "-I", "-c", script], lab=self.paths.lab,
                             cfg=cfg, timeout_s=10)
        self.assertEqual(result.exit_code, 0, result)
        self.assertIn("child-limited", result.stdout)

    def test_disk_growth_budget_is_enforced(self):
        cfg = dict(self.cfg, dir_mib=1)
        script = (
            "open('/lab/grow.bin', 'wb').write(b'x' * (2 * 1024 * 1024))\n"
            "import time; time.sleep(5)\n"
        )
        result = sandbox.run([PY, "-I", "-c", script], lab=self.paths.lab,
                             cfg=cfg, timeout_s=15)
        self.assertEqual(result.limit_hit, "disk", result)
        self.assertLess(result.wall_time, 5)

    def test_disk_growth_is_checked_after_a_quick_exit(self):
        # The writer exits between 0.5 s samples; only the post-exit check can
        # see the overshoot.  Outputs must be left in place (never deleted).
        cfg = dict(self.cfg, dir_mib=1)
        script = "open('/lab/quick.bin', 'wb').write(b'x' * (2 * 1024 * 1024))"
        result = sandbox.run([PY, "-I", "-c", script], lab=self.paths.lab,
                             cfg=cfg, timeout_s=15)
        self.assertEqual(result.limit_hit, "disk", result)
        self.assertTrue((self.paths.lab / "quick.bin").exists(),
                        "disk cleanup must not delete run outputs")
        self.assertIn("disk growth budget", result.stderr)

    def test_file_count_budget_kills_zero_byte_writer(self):
        # Zero-size files add no bytes, so only the file-count poller can stop
        # this shape before it creates an unbounded number of inodes.
        cfg = dict(self.cfg, max_files=10)
        script = (
            "import time\n"
            "for i in range(500):\n"
            "    open(f'/lab/empty{i}', 'w').close()\n"
            "    time.sleep(0.01)\n"
        )
        result = sandbox.run([PY, "-I", "-c", script], lab=self.paths.lab,
                             cfg=cfg, timeout_s=15)
        self.assertEqual(result.limit_hit, "disk", result)
        self.assertIn("entry-count growth budget 10 entries exceeded",
                      result.stderr)
        files = sandbox.disk_usage(self.paths.lab)[1]
        self.assertGreaterEqual(files, 11, "the budget was actually exceeded")
        self.assertLess(files, 500, "the writer was stopped early")

    def test_quick_zero_byte_writer_is_checked_after_exit(self):
        # A writer that finishes between polls is still detected post-exit.
        cfg = dict(self.cfg, max_files=5)
        baseline = sandbox.disk_usage(self.paths.lab)[1]
        script = "for i in range(20): open(f'/lab/q{i}', 'w').close()"
        result = sandbox.run([PY, "-I", "-c", script], lab=self.paths.lab,
                             cfg=cfg, timeout_s=15)
        self.assertEqual(result.limit_hit, "disk", result)
        self.assertIn("entry-count", result.stderr)
        self.assertEqual(sandbox.disk_usage(self.paths.lab)[1] - baseline, 20,
                         "quick-writer files are kept and counted")

    def test_dynamic_file_cap_bounds_run_without_static_limit(self):
        cfg = dict(self.cfg, max_files=0)
        script = (
            "import time\n"
            "for i in range(200):\n"
            "    open(f'/lab/dyn{i}', 'w').close()\n"
            "    time.sleep(0.02)\n"
        )
        with sandbox.growth_cap(None, 4):
            result = sandbox.run([PY, "-I", "-c", script],
                                 lab=self.paths.lab, cfg=cfg, timeout_s=15)
        self.assertEqual(result.limit_hit, "disk", result)
        self.assertIn("entry-count growth budget 4 entries exceeded",
                      result.stderr)
        files = sandbox.disk_usage(self.paths.lab)[1]
        self.assertGreaterEqual(files, 5)
        self.assertLess(files, 200)

    def test_directory_entry_budget_kills_directory_writer(self):
        # Directories are entries: a run that only calls mkdir can exhaust
        # inodes without creating any regular file.
        cfg = dict(self.cfg, max_files=10)
        baseline = sandbox.disk_usage(self.paths.lab)[1]
        script = (
            "import os, time\n"
            "for i in range(500):\n"
            "    os.mkdir(f'/lab/d{i}')\n"
            "    time.sleep(0.01)\n"
        )
        result = sandbox.run([PY, "-I", "-c", script], lab=self.paths.lab,
                             cfg=cfg, timeout_s=15)
        self.assertEqual(result.limit_hit, "disk", result)
        self.assertIn("entry-count growth budget 10 entries exceeded",
                      result.stderr)
        growth = sandbox.disk_usage(self.paths.lab)[1] - baseline
        self.assertGreaterEqual(growth, 11, "the budget was actually exceeded")
        self.assertLess(growth, 500, "the directory writer was stopped early")

    def test_symlink_entry_budget_kills_symlink_writer(self):
        # Symlinks are entries too; they are counted but never followed.
        cfg = dict(self.cfg, max_files=10)
        baseline = sandbox.disk_usage(self.paths.lab)[1]
        script = (
            "import os, time\n"
            "for i in range(500):\n"
            "    os.symlink('/tmp/target', f'/lab/l{i}')\n"
            "    time.sleep(0.01)\n"
        )
        result = sandbox.run([PY, "-I", "-c", script], lab=self.paths.lab,
                             cfg=cfg, timeout_s=15)
        self.assertEqual(result.limit_hit, "disk", result)
        self.assertIn("entry-count growth budget 10 entries exceeded",
                      result.stderr)
        growth = sandbox.disk_usage(self.paths.lab)[1] - baseline
        self.assertGreaterEqual(growth, 11, "the budget was actually exceeded")
        self.assertLess(growth, 500, "the symlink writer was stopped early")
        self.assertTrue(os.path.islink(self.paths.lab / "l0"),
                        "over-budget symlinks are retained")

    def test_fifty_thousand_directory_scale_is_bounded(self):
        # 50k mkdir was the reported bypass.  The entry poller must stop the
        # run long before the whole burst lands.
        cfg = dict(self.cfg, max_files=200)
        baseline = sandbox.disk_usage(self.paths.lab)[1]
        script = (
            "import os, time\n"
            "for i in range(50000):\n"
            "    os.mkdir(f'/lab/scale{i}')\n"
            "    if i % 250 == 0:\n"
            "        time.sleep(0.005)\n"
        )
        result = sandbox.run([PY, "-I", "-c", script], lab=self.paths.lab,
                             cfg=cfg, timeout_s=30)
        self.assertEqual(result.limit_hit, "disk", result)
        growth = sandbox.disk_usage(self.paths.lab)[1] - baseline
        self.assertGreaterEqual(growth, 201)
        self.assertLess(growth, 50000,
                        "the 50k-directory burst was not bounded")

    def test_fifty_thousand_symlink_scale_is_bounded(self):
        cfg = dict(self.cfg, max_files=200)
        baseline = sandbox.disk_usage(self.paths.lab)[1]
        script = (
            "import os, time\n"
            "for i in range(50000):\n"
            "    os.symlink('/tmp/target', f'/lab/scale{i}')\n"
            "    if i % 250 == 0:\n"
            "        time.sleep(0.005)\n"
        )
        result = sandbox.run([PY, "-I", "-c", script], lab=self.paths.lab,
                             cfg=cfg, timeout_s=30)
        self.assertEqual(result.limit_hit, "disk", result)
        growth = sandbox.disk_usage(self.paths.lab)[1] - baseline
        self.assertGreaterEqual(growth, 201)
        self.assertLess(growth, 50000,
                        "the 50k-symlink burst was not bounded")

    def test_dynamic_growth_cap_bounds_run_below_static_budget(self):
        # A session's remaining write budget narrows the static dir_mib for
        # this run only.  The growth poller must kill the writer near the
        # dynamic cap instead of letting it reach the static one.
        cfg = dict(self.cfg, dir_mib=200)
        script = (
            "f = open('/lab/grow.bin', 'wb')\n"
            "import time\n"
            "for _ in range(1000):\n"
            "    f.write(b'x' * (64 * 1024)); f.flush(); time.sleep(0.1)\n"
        )
        cap = 1024 * 1024
        with sandbox.growth_cap(cap):
            result = sandbox.run([PY, "-I", "-c", script],
                                 lab=self.paths.lab, cfg=cfg, timeout_s=15)
        self.assertEqual(result.limit_hit, "disk", result)
        size = (self.paths.lab / "grow.bin").stat().st_size
        # Kill happens within a couple of poll intervals; nowhere near 200 MiB.
        self.assertGreaterEqual(size, cap)
        self.assertLess(size, 8 * 1024 * 1024, size)

    def test_canary_planted_probe_symlink_does_not_touch_host(self):
        # Regression: the canary used to write CANARY_SCRIPT to the fixed lab
        # path ".gochujang_canary.py".  A planted symlink there let sandboxed code
        # (or a prior run) redirect a harness-side write onto a host file.
        host = Path(self.tmp.name) / "host-secret.txt"
        host.write_text("HOST-UNCHANGED\n")
        planted = self.paths.lab / ".gochujang_canary.py"
        try:
            planted.symlink_to(host)
        except OSError as exc:  # pragma: no cover - platform without symlinks
            self.skipTest(f"cannot create symlinks: {exc}")
        result = sandbox.canary(self.paths.lab, self.cfg)
        self.assertTrue(result["ok"], result)
        self.assertEqual(host.read_text(), "HOST-UNCHANGED\n")
        self.assertIn("aggregate_containment", result)
        self.assertIn("cgroup_unit", result)

    def test_canary_refuses_symlinked_lab(self):
        target = Path(self.tmp.name) / "real-lab"
        target.mkdir()
        link = Path(self.tmp.name) / "linked-lab"
        try:
            link.symlink_to(target, target_is_directory=True)
        except OSError as exc:  # pragma: no cover
            self.skipTest(f"cannot create symlinks: {exc}")
        with self.assertRaises(sandbox.SandboxError):
            sandbox._assert_plain_dir(link)

    def test_disk_usage_helper(self):
        payload = b"y" * 4096
        (self.paths.lab / "artifact.bin").write_bytes(payload)
        self.assertGreaterEqual(sandbox.disk_usage_bytes(self.paths.lab), len(payload))

    def test_unreadable_directory_is_an_audit_failure_and_kills_run(self):
        if os.geteuid() == 0:
            self.skipTest("root can read chmod-000 directories")
        cfg = dict(self.cfg, dir_mib=200)
        script = (
            "import os, time\n"
            "os.mkdir('/lab/hidden')\n"
            "open('/lab/hidden/blob.bin', 'wb').write(b'x' * (2 * 1024 * 1024))\n"
            "os.chmod('/lab/hidden', 0o000)\n"
            "time.sleep(10)\n"
        )
        hidden = self.paths.lab / "hidden"

        def _restore() -> None:
            try:
                os.chmod(hidden, 0o700)
            except OSError:
                pass

        self.addCleanup(_restore)
        result = sandbox.run([PY, "-I", "-c", script], lab=self.paths.lab,
                             cfg=cfg, timeout_s=15)
        self.assertIsNotNone(result.audit_failure, result)
        self.assertEqual(result.limit_hit, "disk")
        self.assertIn("accounting failed closed", result.stderr)
        self.assertLess(result.wall_time, 5,
                        "the poller must kill on the audit failure, not wait out the run")
        # The fail-closed scan still cannot be tricked into reporting zero.
        with self.assertRaises(sandbox.DiskAuditError):
            sandbox.disk_usage_bytes(self.paths.lab)

    def test_fast_multi_file_writer_overshoot_is_bounded(self):
        # Adversarial shape: several large files written back-to-back.  With
        # tight polling the run is killed near the remaining budget instead of
        # being seen only after all files have landed.
        cfg = dict(self.cfg, dir_mib=200, disk_poll_s=0.01)
        file_mib = 12
        script = (
            "import time\n"
            "for i in range(3):\n"
            "    f = open(f'/lab/f{i}.bin', 'wb')\n"
            "    for _ in range(%d):\n"
            "        f.write(b'x' * (1024 * 1024)); f.flush(); time.sleep(0.002)\n"
            "    f.close()\n" % file_mib
        )
        cap = 8 * sandbox.MIB
        with sandbox.growth_cap(cap):
            result = sandbox.run([PY, "-I", "-c", script],
                                 lab=self.paths.lab, cfg=cfg, timeout_s=15)
        self.assertEqual(result.limit_hit, "disk", result)
        used = sandbox.disk_usage_bytes(self.paths.lab)
        # All three files would be 3 x 12 MiB.  Allow the cap plus at most two
        # in-flight file steps to absorb scheduler/scan jitter.
        self.assertLess(used, cap + 2 * file_mib * sandbox.MIB, used)
        self.assertLess(result.wall_time, 1.0)

    def test_termination_leaves_unrelated_processes_alone(self):
        bystander = subprocess.Popen(["/usr/bin/sleep", "30"])
        try:
            result = sandbox.run([PY, "-I", "-c", "import time; time.sleep(30)"],
                                 lab=self.paths.lab, cfg=self.cfg, timeout_s=1)
            self.assertTrue(result.timed_out)
            self.assertIsNone(bystander.poll(), "containment killed an unrelated process")
        finally:
            bystander.kill()
            bystander.wait(timeout=5)


class ClassificationTests(unittest.TestCase):
    """Synthetic process outcomes: real signals win, markers are supplementary."""

    def _classify(self, exit_code, **kwargs):
        params = {"timed_out": False, "disk_exceeded": False,
                  "cgroup_result": None, "stdout": "", "stderr": ""}
        params.update(kwargs)
        return sandbox._classify(exit_code, **params)

    def test_disk_growth_wins(self):
        self.assertEqual(self._classify(0, disk_exceeded=True), "disk")

    def test_wall_deadline(self):
        self.assertEqual(self._classify(-signal.SIGKILL, timed_out=True),
                         "wall_timeout")

    def test_sigxcpu_is_cpu(self):
        self.assertEqual(self._classify(-signal.SIGXCPU), "cpu")

    def test_sigxcpu_beats_a_misleading_stderr_marker(self):
        self.assertEqual(
            self._classify(-signal.SIGXCPU, stderr="MemoryError"), "cpu")

    def test_sigkill_with_cgroup_oom_is_memory(self):
        self.assertEqual(
            self._classify(-signal.SIGKILL, cgroup_result="oom-kill"), "memory")

    def test_sigterm_with_cgroup_oom_is_memory(self):
        # Multi-process aggregate OOM: systemd-run observes SIGTERM.
        self.assertEqual(
            self._classify(-signal.SIGTERM, cgroup_result="oom-kill"), "memory")

    def test_sigkill_without_oom_signal_is_not_guessed(self):
        self.assertIsNone(
            self._classify(-signal.SIGKILL, cgroup_result="success"))

    def test_nproc_eagain_marker_is_tasks(self):
        self.assertEqual(
            self._classify(1, stderr="OSError: [Errno 11] Resource temporarily unavailable"),
            "tasks")

    def test_rlimit_as_memory_marker_is_memory(self):
        self.assertEqual(self._classify(1, stderr="MemoryError"), "memory")

    def test_markers_on_success_are_ignored(self):
        self.assertIsNone(self._classify(0, stdout="MemoryError EAGAIN"))


class TerminationSafetyTests(unittest.TestCase):
    class _Proc:
        def __init__(self, pid=4242, alive=True):
            self.pid = pid
            self._alive = alive

        def poll(self):
            return None if self._alive else 0

    def test_cgroup_is_killed_before_the_child_group(self):
        calls = []

        def fake_run(argv, **kwargs):
            calls.append(("systemctl", list(argv)))
            return SimpleNamespace(returncode=0)

        def fake_getpgid(pid):
            return 5000 if pid == 4242 else 1

        def fake_killpg(pgid, sig):
            calls.append(("killpg", pgid, sig))

        with mock.patch.object(sandbox.shutil, "which",
                               return_value="/usr/bin/systemctl"), \
             mock.patch.object(sandbox.subprocess, "run", side_effect=fake_run), \
             mock.patch.object(sandbox.os, "getpgid", side_effect=fake_getpgid), \
             mock.patch.object(sandbox.os, "killpg", side_effect=fake_killpg):
            sandbox._terminate(self._Proc(), "gochujang-sbx-abcdef")

        self.assertEqual(calls[0][0], "systemctl")
        self.assertIn("--kill-whom=all", calls[0][1])
        self.assertIn("gochujang-sbx-abcdef.scope", calls[0][1])
        self.assertEqual(calls[-1], ("killpg", 5000, signal.SIGKILL))

    def test_reaped_child_is_never_group_killed(self):
        calls = []

        def fake_run(argv, **kwargs):
            calls.append(("systemctl", list(argv)))
            return SimpleNamespace(returncode=0)

        def fake_killpg(pgid, sig):
            calls.append(("killpg", pgid, sig))

        with mock.patch.object(sandbox.shutil, "which",
                               return_value="/usr/bin/systemctl"), \
             mock.patch.object(sandbox.subprocess, "run", side_effect=fake_run), \
             mock.patch.object(sandbox.os, "killpg", side_effect=fake_killpg):
            sandbox._terminate(self._Proc(alive=False), "gochujang-sbx-abcdef")
        self.assertTrue(calls, "the cgroup is still killed")
        self.assertTrue(all(call[0] == "systemctl" for call in calls))

    def test_foreign_unit_names_are_never_signalled(self):
        calls = []
        with mock.patch.object(sandbox.shutil, "which",
                               return_value="/usr/bin/systemctl"), \
             mock.patch.object(sandbox.subprocess, "run",
                               side_effect=lambda argv, **k: calls.append(list(argv))):
            sandbox._release_scope("systemd-logind")
            sandbox._release_scope(None)
        self.assertEqual(calls, [])

    def test_release_is_idempotent_for_own_unit(self):
        calls = []
        with mock.patch.object(sandbox.shutil, "which",
                               return_value="/usr/bin/systemctl"), \
             mock.patch.object(sandbox.subprocess, "run",
                               side_effect=lambda argv, **k: calls.append(list(argv))):
            sandbox._release_scope("gochujang-sbx-abcdef")
            sandbox._release_scope("gochujang-sbx-abcdef")
        # kill, stop, reset-failed twice; every target is the exact own unit.
        self.assertEqual(len(calls), 6)
        for argv in calls:
            self.assertIn("gochujang-sbx-abcdef.scope", argv)


@unittest.skipUnless(sandbox.available(), "bubblewrap is not installed")
class DoctorContainmentTests(unittest.TestCase):
    def test_doctor_canary_exposes_containment_mode(self):
        from gochujang import doctor
        from gochujang.config import load as load_config

        with tempfile.TemporaryDirectory() as tmp:
            paths = make_paths(tmp)
            report = doctor.run_doctor(paths, load_config(paths),
                                       include_network=False)
        check = next(c for c in report["checks"] if c["name"] == "sandbox_canary")
        detail = check["detail"]
        self.assertIsInstance(detail, dict, detail)
        self.assertIn(detail["aggregate_containment"], ("cgroup", "per_process"))
        self.assertIn("cgroup_unit", detail)
        self.assertIn("limits", detail)


if __name__ == "__main__":
    unittest.main()
