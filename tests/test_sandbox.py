from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import _bootstrap  # noqa: F401
from helpers import make_paths

from gochu import sandbox


@unittest.skipUnless(sandbox.available(), "bubblewrap is not installed")
class SandboxTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.paths = make_paths(self.tmp.name)
        self.cfg = {"enabled": True, "wall_s": 30, "wall_hard_s": 60,
                    "fsize_mib": 50, "tasks": 64, "output_bytes": 1024 * 1024,
                    "python": "/usr/bin/python3"}

    def tearDown(self):
        self.tmp.cleanup()

    def test_canaries(self):
        result = sandbox.canary(self.paths.lab, self.cfg)
        self.assertTrue(result["ok"], result)

    def test_timeout_kills_process(self):
        result = sandbox.run(
            ["/usr/bin/python3", "-I", "-c", "import time; time.sleep(5)"],
            lab=self.paths.lab, cfg=self.cfg, timeout_s=1)
        self.assertTrue(result.timed_out)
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
        result = sandbox.run(["/usr/bin/python3", "-I", "/lab/run.py"],
                             lab=exp, cfg=self.cfg, timeout_s=20,
                             extra_ro_binds=[(lab, "/lab/input")])
        self.assertEqual(result.exit_code, 0, result.stderr)
        payload = (exp / "result.json").read_text()
        self.assertIn("hello-lab", payload)
        self.assertIn('"input_readonly": true', payload)

    def test_output_is_capped(self):
        cfg = dict(self.cfg, output_bytes=1000)
        result = sandbox.run(["/usr/bin/python3", "-I", "-c",
                              "print('x'*100000)"], lab=self.paths.lab,
                             cfg=cfg, timeout_s=20)
        self.assertTrue(result.truncated)
        self.assertLessEqual(len(result.stdout), 1000)


if __name__ == "__main__":
    unittest.main()
