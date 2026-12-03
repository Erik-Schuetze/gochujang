from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

import _bootstrap  # noqa: F401
from helpers import make_paths

from gochu.db import Store
from gochu.paths import find_root


class DbTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.paths = make_paths(self.tmp.name)
        self.store = Store(self.paths)
        self.store.migrate()

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_migrate_idempotent_and_integrity(self):
        self.assertEqual(self.store.migrate(), 1)
        self.assertEqual(self.store.migrate(), 1)
        self.assertEqual(self.store.integrity(), "ok")
        self.assertEqual(self.store.schema_version(), 1)

    def test_formal_question_requires_contract_and_origin(self):
        with self.assertRaises(ValueError):
            self.store.add_question(session_id=None, text="vague?", kind="formal")
        qid = self.store.add_question(
            session_id=None, text="does x drive y?", kind="formal", scope="synthetic",
            measurable_outcome="y1 error", falsification="error > tolerance",
            required_evidence="observed y1", origin={"observation_ids": ["OBS-x"]})
        self.assertTrue(qid.startswith("Q-"))

    def test_exploratory_question_needs_no_contract(self):
        qid = self.store.add_question(session_id=None, text="what is this?")
        row = self.store.get_question(qid)
        self.assertEqual(row["kind"], "exploratory")

    def test_numeric_prediction_and_surprise(self):
        pid = self.store.add_prediction(
            session_id=None, target={"kind": "observation"}, expected={"kind": "numeric", "value": 1.0},
            tolerance=0.1)
        ok = self.store.resolve_prediction(pid, 1.05)
        self.assertTrue(ok["success"])
        pid2 = self.store.add_prediction(
            session_id=None, target={"kind": "observation"}, expected={"kind": "numeric", "value": 1.0},
            tolerance=0.1)
        bad = self.store.resolve_prediction(pid2, 3.0)
        self.assertFalse(bad["success"])
        self.assertEqual(bad["error_kind"], "mae")
        surprises = self.store.all("SELECT * FROM surprises")
        self.assertEqual(len(surprises), 1)

    def test_probability_prediction_brier(self):
        pid = self.store.add_prediction(
            session_id=None, target={"kind": "experiment"},
            expected={"kind": "probability", "p": 0.8}, probability=0.8)
        out = self.store.resolve_prediction(pid, True)
        self.assertAlmostEqual(out["brier"], 0.04)
        self.assertTrue(out["success"])

    def test_revision_preserves_versions(self):
        t1 = self.store.add_theory(session_id=None, statement="v1", version=1)
        rev = self.store.add_revision(session_id=None, theory_id=t1, from_version=1,
                                      to_version=2, reason="error")
        t2 = self.store.add_theory(session_id=None, statement="v2", version=2, supersedes=t1)
        self.assertTrue(rev.startswith("REV-"))
        self.assertEqual(self.store.get_theory(t1)["version"], 1)
        self.assertEqual(self.store.get_theory(t2)["supersedes"], t1)

    def test_search_and_no_weak_match(self):
        self.store.add_note(session_id=None, text="CPU frequency varied between cores")
        hits = self.store.search("frequency")
        self.assertTrue(hits)
        self.assertEqual(self.store.search("zzzzunfindable"), [])

    def test_readonly_connection_refuses_writes(self):
        self.store.migrate()
        conn = self.store.connect(readonly=True)
        with self.assertRaises(sqlite3.OperationalError):
            conn.execute("INSERT INTO notes(id,session_id,text,created_at) VALUES ('x',NULL,'x','x')")

    def test_recent_observations_excludes_heldout_and_orders_by_rowid(self):
        sid = self.store.create_session(
            mode="open", trigger="test", config_json="{}", model_meta_json="{}",
            budget_json="{}")
        first = self.store.add_observation(
            session_id=sid, world="synthetic", action="probe",
            action_json={"x": 0.0, "y": 0.0}, content="first",
            features={"y1": 0.0, "y2": 0.0})
        second = self.store.add_observation(
            session_id=sid, world="synthetic", action="probe",
            action_json={"x": 0.5, "y": 0.5}, content="second",
            features={"y1": 0.5, "y2": 0.5})
        held = self.store.add_observation(
            session_id=sid, world="synthetic", action="probe",
            action_json={"x": 1.0, "y": 1.0}, content="held",
            features={"y1": 1.0, "y2": 1.0}, is_heldout=True)
        rows = self.store.recent_observations(10)
        ids = [row["id"] for row in rows]
        # Same second-resolution timestamp: rowid breaks the tie.
        self.assertEqual(ids, [second, first])
        self.assertNotIn(held, ids)
        self.assertEqual(
            self.store.recent_observations(10, exclude_session=sid), [])
        activity = self.store.recent_activity(3)
        self.assertEqual(activity[0]["world"], "synthetic")
        self.assertEqual(activity[0]["action"], "probe")


class FindRootTests(unittest.TestCase):
    def test_explicit_empty_root_is_honored(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(find_root(Path(tmp)), Path(tmp).resolve())

    def test_explicit_child_finds_marked_parent(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "config").mkdir()
            (root / "config" / "gochu.toml").write_text("")
            child = root / "a" / "b"
            child.mkdir(parents=True)
            self.assertEqual(find_root(child), root.resolve())


if __name__ == "__main__":
    unittest.main()
