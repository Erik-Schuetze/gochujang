from __future__ import annotations

import sqlite3
import tempfile
import unittest

import _bootstrap  # noqa: F401
from helpers import make_paths

from gochu.db import Store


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


if __name__ == "__main__":
    unittest.main()
