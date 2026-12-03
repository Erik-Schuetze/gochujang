from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path

import _bootstrap  # noqa: F401
from helpers import make_paths

from gochu import sandbox

PY = "/usr/bin/python3"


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

    def test_disk_usage_helper(self):
        payload = b"y" * 4096
        (self.paths.lab / "artifact.bin").write_bytes(payload)
        self.assertGreaterEqual(sandbox.disk_usage_bytes(self.paths.lab), len(payload))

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


if __name__ == "__main__":
    unittest.main()
