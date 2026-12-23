from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

import _bootstrap  # noqa: F401
from helpers import make_paths

from gochujang import db as db_module
from gochujang import util
from gochujang.db import (SCHEMA_VERSION, SYNTHETIC_WORLDS, Store,
                      research_session_sql, serialize_observation)
from gochujang.paths import find_root
from gochujang.status import build_status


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
        self.assertEqual(SCHEMA_VERSION, 2)
        self.assertEqual(self.store.migrate(), SCHEMA_VERSION)
        self.assertEqual(self.store.migrate(), SCHEMA_VERSION)
        self.assertEqual(self.store.integrity(), "ok")
        self.assertEqual(self.store.schema_version(), SCHEMA_VERSION)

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

    # -------------------------------------------------- schema v2 migration
    def test_v1_database_migrates_in_place_preserving_rows(self):
        with tempfile.TemporaryDirectory() as tmp:
            paths = make_paths(tmp)
            paths.db.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(paths.db)
            conn.executescript("""
                CREATE TABLE schema_migrations (
                    version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL, note TEXT);
                CREATE TABLE sessions (
                    id TEXT PRIMARY KEY, started_at TEXT NOT NULL, ended_at TEXT,
                    status TEXT NOT NULL DEFAULT 'running', trigger TEXT, mode TEXT,
                    config_json TEXT, model_meta_json TEXT, budget_json TEXT,
                    summary TEXT, last_step INTEGER NOT NULL DEFAULT 0, pid INTEGER,
                    created_at TEXT NOT NULL);
                CREATE TABLE observations (
                    id TEXT PRIMARY KEY, session_id TEXT, world TEXT NOT NULL,
                    action TEXT NOT NULL, action_json TEXT, content TEXT NOT NULL,
                    features_json TEXT, noise_estimate REAL,
                    is_heldout INTEGER NOT NULL DEFAULT 0, source TEXT,
                    trust TEXT NOT NULL DEFAULT 'harness', content_hash TEXT,
                    created_at TEXT NOT NULL);
                CREATE TABLE artifacts (
                    id TEXT PRIMARY KEY, session_id TEXT, name TEXT NOT NULL,
                    kind TEXT NOT NULL DEFAULT 'file', path TEXT NOT NULL, hash TEXT,
                    size INTEGER, manifest_json TEXT, created_at TEXT NOT NULL);
                CREATE TABLE questions (
                    id TEXT PRIMARY KEY, session_id TEXT, text TEXT NOT NULL,
                    kind TEXT NOT NULL DEFAULT 'exploratory',
                    status TEXT NOT NULL DEFAULT 'open', scope TEXT,
                    measurable_outcome TEXT, falsification TEXT,
                    required_evidence TEXT, estimated_cost REAL, expected_lp_json TEXT,
                    origin_json TEXT, mission_link TEXT, parent_id TEXT,
                    predicted_lp REAL, realized_lp REAL, created_at TEXT NOT NULL);
                CREATE TABLE predictions (
                    id TEXT PRIMARY KEY, session_id TEXT, theory_id TEXT,
                    question_id TEXT, target_json TEXT NOT NULL,
                    expected_json TEXT NOT NULL, probability REAL, tolerance REAL,
                    error_kind TEXT, error_value REAL, brier REAL,
                    resolved INTEGER NOT NULL DEFAULT 0, resolved_at TEXT,
                    is_heldout INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL);
                INSERT INTO schema_migrations(version, applied_at, note)
                    VALUES (1, '2026-01-01T00:00:00+00:00', 'initial M1 schema');
                INSERT INTO sessions(id,started_at,status,trigger,created_at)
                    VALUES ('S-old','2026-01-01T00:00:00+00:00','finished','cli',
                            '2026-01-01T00:00:00+00:00');
                INSERT INTO observations(id,session_id,world,action,action_json,content,
                    features_json,source,trust,content_hash,created_at)
                    VALUES ('OBS-old','S-old','web','fetch','{}','legacy','{}',
                            'https://example.org/a','external','hash-old',
                            '2026-01-01T00:00:00+00:00');
                INSERT INTO artifacts(id,session_id,name,kind,path,created_at)
                    VALUES ('ART-old','S-old','a.txt','file','lab/a.txt',
                            '2026-01-01T00:00:00+00:00');
                INSERT INTO questions(id,text,created_at)
                    VALUES ('Q-old','legacy question','2026-01-01T00:00:00+00:00');
                INSERT INTO predictions(id,session_id,target_json,expected_json,
                    created_at)
                    VALUES ('P-old','S-old','{"kind":"observation"}',
                            '{"kind":"numeric","value":1.0}',
                            '2026-01-01T00:00:00+00:00');
                PRAGMA user_version=1;
            """)
            conn.commit()
            conn.close()

            store = Store(paths)
            self.assertEqual(store.migrate(), 2)
            self.assertEqual(store.schema_version(), 2)
            obs = store.get_observation("OBS-old")
            self.assertEqual(obs["content"], "legacy")
            self.assertEqual(obs["source"], "https://example.org/a")
            self.assertIsNone(obs["requested_url"])
            self.assertIsNone(obs["provenance_json"])
            self.assertEqual(store.get_question("Q-old")["text"], "legacy question")
            self.assertEqual(store.one("SELECT path FROM artifacts WHERE id='ART-old'")["path"],
                             "lab/a.txt")
            obs_cols = {r["name"] for r in store.all("PRAGMA table_info(observations)")}
            self.assertTrue({"requested_url", "final_url", "retrieved_at", "http_status",
                             "content_type", "raw_sha256", "provenance_json"} <= obs_cols)
            art_cols = {r["name"] for r in store.all("PRAGMA table_info(artifacts)")}
            self.assertTrue({"content_type", "step_id", "source"} <= art_cols)
            sess_cols = {r["name"] for r in store.all("PRAGMA table_info(sessions)")}
            self.assertTrue({"prompt_sha256", "config_sha256", "server_json",
                             "git_commit", "overrides_json"} <= sess_cols)
            pred_cols = {r["name"] for r in store.all("PRAGMA table_info(predictions)")}
            self.assertTrue({"target_key", "context_json", "resolved_by_kind",
                             "resolved_by_id", "resolved_session_id",
                             "resolution_note"} <= pred_cols)
            self.assertEqual(
                store.one("SELECT resolved FROM predictions WHERE id='P-old'")["resolved"],
                0)
            versions = [r["version"] for r in store.all(
                "SELECT version FROM schema_migrations ORDER BY version")]
            self.assertEqual(versions, [1, 2])
            # New writes work against the migrated file.
            oid = store.add_observation(
                session_id="S-old", world="web", action="fetch", action_json={},
                content="new", features={}, requested_url="https://example.org/b",
                final_url="https://example.org/b", retrieved_at="2026-01-02T00:00:00+00:00",
                http_status=200, content_type="text/html", raw_sha256="abc",
                provenance={"engine": "test"})
            self.assertEqual(store.get_observation(oid)["http_status"], 200)
            self.assertEqual(store.integrity(), "ok")
            store.close()

    # ------------------------------------------------------- provenance / use
    def test_observation_provenance_round_trip(self):
        provenance = {
            "redirect_chain": ["https://a.example/1", "https://a.example/2"],
            "engines": ["alpha", "beta"], "rank": 3, "title": "T",
            "extractor": "readability", "cache_hit": True, "pdf": False,
            "license": "CC BY-SA", "published": "2025-01-01",
        }
        oid = self.store.add_observation(
            session_id=None, world="web", action="search", action_json={"q": "x"},
            content="result body", features={"n": 1}, source="https://a.example/2",
            trust="external", requested_url="https://a.example/1",
            final_url="https://a.example/2", retrieved_at="2026-01-01T00:00:00+00:00",
            http_status=200, content_type="text/html", raw_sha256="deadbeef",
            provenance=provenance)
        row = self.store.get_observation(oid)
        self.assertEqual(row["requested_url"], "https://a.example/1")
        self.assertEqual(row["final_url"], "https://a.example/2")
        self.assertEqual(row["http_status"], 200)
        self.assertEqual(row["content_type"], "text/html")
        self.assertEqual(row["raw_sha256"], "deadbeef")
        # Existing semantics remain untouched.
        self.assertEqual(row["trust"], "external")
        self.assertEqual(row["content_hash"], util.sha256_text("result body"))
        serialized = serialize_observation(row)
        self.assertEqual(serialized["provenance"], provenance)
        self.assertEqual(serialized["action"], "search")
        recents = self.store.recent_observations(5)
        self.assertEqual(recents[0]["provenance_json"], util.dumps(provenance))
        self.assertEqual(serialize_observation(recents[0])["provenance"], provenance)

    def test_search_sources_are_stored_ordered(self):
        oid = self.store.add_observation(
            session_id=None, world="web", action="search", action_json={"q": "x"},
            content="search page", features={}, source="https://s.example",
            trust="external")
        second = self.store.add_observation_source(
            observation_id=oid, rank=2, url="https://b.example",
            title="B", snippet="second", engine="alpha",
            retrieved_at="2026-01-01T00:00:00+00:00")
        first = self.store.add_observation_source(
            observation_id=oid, rank=1, url="https://a.example",
            title="A", snippet="first", engine="beta",
            retrieved_at="2026-01-01T00:00:00+00:00")
        bulk = self.store.add_observation_sources(oid, [
            {"rank": 3, "url": "https://c.example", "title": "C", "engine": "alpha"},
        ])
        rows = self.store.list_observation_sources(oid)
        self.assertEqual([r["url"] for r in rows],
                         ["https://a.example", "https://b.example", "https://c.example"])
        self.assertEqual(rows[0]["rank"], 1)
        self.assertEqual(rows[0]["engine"], "beta")
        self.assertTrue(all(isinstance(i, int) for i in (first, second, *bulk)))
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.add_observation_source(observation_id="OBS-missing", rank=1,
                                              url="https://x.example")

    def test_source_breakdown_by_domain_and_provenance(self):
        oid = self.store.add_observation(
            session_id=None, world="web", action="fetch", action_json={},
            content="a", features={}, source="https://www.alpha.example/page",
            trust="external", requested_url="https://www.alpha.example/page",
            final_url="https://alpha.example/page",
            provenance={"engines": ["alpha"], "cache_hit": True, "pdf": True})
        self.store.add_observation(
            session_id=None, world="web", action="fetch", action_json={},
            content="b", features={}, source="https://beta.example/x",
            trust="external", final_url="https://beta.example/x",
            provenance={"engine": "beta"})
        breakdown = self.store.source_breakdown()
        domains = {item["domain"]: item["count"] for item in breakdown["domains"]}
        self.assertEqual(domains.get("alpha.example"), 1)
        self.assertEqual(domains.get("beta.example"), 1)
        engines = {item["engine"]: item["count"] for item in breakdown["engines"]}
        self.assertEqual(engines, {"alpha": 1, "beta": 1})
        self.assertEqual(breakdown["cache_hits"], 1)
        self.assertEqual(breakdown["pdf_documents"], 1)
        self.assertIn(oid, [r["id"] for r in self.store.recent_observations(5)])

    # ---------------------------------------------------- question lifecycle
    def test_question_lifecycle_transitions_history_and_illegal_moves(self):
        qid = self.store.add_question(session_id=None, text="does x drive y?")
        parked = self.store.park_question(qid, note="need data")
        self.assertEqual(parked["from_status"], "open")
        self.assertEqual(parked["to_status"], "parked")
        self.assertEqual(self.store.get_question(qid)["status"], "parked")
        with self.assertRaises(ValueError):
            self.store.park_question(qid)  # parked -> parked is illegal
        with self.assertRaises(ValueError):
            self.store.reopen_question(qid)  # parked is not concluded
        with self.assertRaises(ValueError):
            self.store.conclude_question(qid, note="   ")
        concluded = self.store.conclude_question(
            qid, note="x does drive y", episode_ids=["EP-1"],
            experiment_ids=["EXP-1"], observation_ids=["OBS-1", "OBS-2"])
        self.assertEqual(concluded["to_status"], "concluded")
        self.assertEqual(concluded["evidence"], {
            "episode_ids": ["EP-1"], "experiment_ids": ["EXP-1"],
            "observation_ids": ["OBS-1", "OBS-2"]})
        row = self.store.get_question(qid)
        self.assertEqual(row["status"], "concluded")
        self.assertEqual(row["latest_conclusion"]["note"], "x does drive y")
        self.assertEqual(row["latest_conclusion"]["evidence"]["observation_ids"],
                         ["OBS-1", "OBS-2"])
        with self.assertRaises(ValueError):
            self.store.conclude_question(qid, note="again")  # concluded -> concluded
        self.store.reopen_question(qid, note="new evidence")
        self.assertEqual(self.store.get_question(qid)["status"], "open")
        second = self.store.conclude_question(qid, note="revised conclusion")
        history = self.store.question_status_history(qid)
        self.assertEqual([e["event"] for e in history],
                         ["park", "conclude", "reopen", "conclude"])
        self.assertEqual(history[1]["note"], "x does drive y")
        self.assertEqual(history[3]["note"], "revised conclusion")
        # Prior conclusions are never overwritten; latest is the newest event.
        self.assertEqual(self.store.latest_conclusion(qid)["id"], second["id"])
        self.assertEqual(self.store.latest_conclusion(qid)["note"],
                         "revised conclusion")
        with self.assertRaises(KeyError):
            self.store.park_question("Q-missing")
        with self.assertRaises(KeyError):
            self.store.question_status_history("Q-missing")

    # ------------------------------------------------------ artifacts metadata
    def test_artifact_metadata_and_registered_paths(self):
        aid = self.store.add_artifact(
            session_id=None, name="plot.png", path="lab/artifacts/plot.png",
            hash="h", size=10, kind="figure", manifest={"m": 1},
            content_type="image/png", step_id=7, source="fs_write")
        row = self.store.one("SELECT * FROM artifacts WHERE id=?", (aid,))
        self.assertEqual(row["content_type"], "image/png")
        self.assertEqual(row["step_id"], 7)
        self.assertEqual(row["source"], "fs_write")
        listed = self.store.list_artifacts(10)
        self.assertEqual(listed[0]["id"], aid)
        self.assertEqual(listed[0]["content_type"], "image/png")
        self.assertEqual(self.store.list_artifacts(10, registered=True)[0]["id"], aid)
        self.assertEqual(self.store.list_artifacts(10, registered=False), [])
        self.assertIn("lab/artifacts/plot.png",
                      self.store.registered_artifact_paths())

    # ------------------------------------------------------ research filters
    def _seed_scope_fixture(self):
        real = self.store.create_session(
            mode="open", trigger="cli", config_json="{}",
            model_meta_json="{}", budget_json="{}")
        mock = self.store.create_session(
            mode="open", trigger="mock", config_json="{}",
            model_meta_json="{}", budget_json="{}")
        real_web = self.store.add_observation(
            session_id=real, world="web", action="fetch", action_json={},
            content="real web", features={}, source="https://real.example/x",
            trust="external")
        real_syn = self.store.add_observation(
            session_id=real, world="synthetic", action="probe", action_json={},
            content="real calibration", features={}, trust="harness")
        mock_web = self.store.add_observation(
            session_id=mock, world="web", action="fetch", action_json={},
            content="mock web", features={}, source="https://mock.example/x",
            trust="external")
        return real, mock, real_web, real_syn, mock_web

    def test_research_filters_exclude_without_deleting(self):
        real, mock, real_web, real_syn, mock_web = self._seed_scope_fixture()
        filtered = self.store.recent_observations(
            20, exclude_mock=True, exclude_worlds=SYNTHETIC_WORLDS)
        self.assertEqual([r["id"] for r in filtered], [real_web])
        # Rows are still present in the database.
        self.assertEqual(int(self.store.one(
            "SELECT COUNT(*) AS n FROM observations")["n"]), 3)
        activity = self.store.recent_activity(
            5, exclude_mock=True, exclude_worlds=SYNTHETIC_WORLDS)
        self.assertEqual([(r["world"], r["action"], r["n"]) for r in activity],
                         [("web", "fetch", 1)])
        # Explicitly asking for synthetic/mock surfaces them again.
        unfiltered = self.store.recent_observations(
            20, exclude_mock=False, exclude_worlds=())
        self.assertEqual({r["id"] for r in unfiltered},
                         {real_web, real_syn, mock_web})
        breakdown = self.store.source_breakdown(
            exclude_worlds=SYNTHETIC_WORLDS)
        domains = {item["domain"] for item in breakdown["domains"]}
        self.assertEqual(domains, {"real.example"})

    def test_stats_research_defaults_and_raw_option(self):
        real, mock, real_web, real_syn, mock_web = self._seed_scope_fixture()
        default = self.store.stats()
        self.assertEqual(default["sessions"], 1)
        self.assertEqual(default["observations"], 1)
        self.assertEqual(default["worlds"], {"web": 2, "synthetic": 1})
        self.assertEqual(default["excluded"]["mock_sessions"], 1)
        self.assertEqual(default["excluded"]["mock_observations"], 1)
        self.assertEqual(default["excluded"]["synthetic_observations"], 1)
        included = self.store.stats(include_mock=True, include_synthetic=True)
        self.assertEqual(included["sessions"], 2)
        self.assertEqual(included["observations"], 3)
        raw = self.store.stats(raw=True)
        self.assertEqual(raw["sessions"], 2)
        self.assertEqual(raw["observations"], 3)
        self.assertTrue(raw["filters"]["raw"])

    def test_status_excludes_mock_and_synthetic_by_default(self):
        real, mock, real_web, real_syn, mock_web = self._seed_scope_fixture()
        real_q = self.store.add_question(session_id=real, text="real question")
        mock_q = self.store.add_question(session_id=mock, text="mock question")
        self.store.add_artifact(
            session_id=mock, name="mock.txt", path="lab/mock.txt", hash="h",
            size=1, source="manual")
        status = build_status(self.paths, self.store, state="idle")
        self.assertEqual(status["counts"]["observations"], 1)
        self.assertEqual(status["evidence_balance"], {"external": 1})
        self.assertEqual([q["id"] for q in status["open_questions"]], [real_q])
        self.assertIsNone(status["last_artifact"])
        self.assertEqual(status["research_scope"]["excluded"]["mock_sessions"], 1)
        self.assertEqual(status["research_scope"]["excluded"]["synthetic_observations"], 1)
        self.assertEqual(status["research_scope"]["worlds"],
                         {"web": 2, "synthetic": 1})
        self.assertEqual(status["research_scope"]["sources"]["domains"],
                         [{"domain": "real.example", "count": 1}])
        included = build_status(self.paths, self.store, state="idle",
                                include_mock=True, include_synthetic=True)
        self.assertEqual(included["counts"]["observations"], 3)
        self.assertEqual(included["evidence_balance"],
                         {"external": 2, "harness": 1})
        self.assertEqual({q["id"] for q in included["open_questions"]},
                         {real_q, mock_q})
        self.assertIsNotNone(included["last_artifact"])

    # ------------------------------------ synthetic session-mode containment
    def test_research_scope_excludes_synthetic_mode_sessions(self):
        real = self.store.create_session(
            mode="open", trigger="cli", config_json="{}",
            model_meta_json=util.dumps({"kind": "llama"}), budget_json="{}")
        synth = self.store.create_session(
            mode="synthetic", trigger="cli", config_json="{}",
            model_meta_json=util.dumps({"kind": "llama"}), budget_json="{}")
        mock = self.store.create_session(
            mode="open", trigger="mock", config_json="{}",
            model_meta_json=util.dumps({"kind": "mock"}), budget_json="{}")
        real_web = self.store.add_observation(
            session_id=real, world="web", action="fetch", action_json={},
            content="real web evidence", features={},
            source="https://real.example/a", trust="external")
        synth_web = self.store.add_observation(
            session_id=synth, world="web", action="fetch", action_json={},
            content="synthetic-mode web evidence", features={},
            source="https://synthmode.example/a", trust="harness")
        synth_local = self.store.add_observation(
            session_id=synth, world="local", action="cpu_freq", action_json={},
            content="synthetic-mode local evidence", features={},
            source="local:synthmode", trust="harness")
        synth_world = self.store.add_observation(
            session_id=synth, world="synthetic", action="probe", action_json={},
            content="synthetic-mode calibration", features={},
            source="synthetic:synthmode", trust="harness")
        mock_web = self.store.add_observation(
            session_id=mock, world="web", action="fetch", action_json={},
            content="mock web evidence", features={},
            source="https://mock.example/a", trust="external")

        # Default research reads drop the synthetic-mode session even though
        # its observation worlds are local/compute/web rather than synthetic.
        self.assertEqual(
            [r["id"] for r in self.store.recent_observations(
                20, exclude_worlds=SYNTHETIC_WORLDS)],
            [real_web])
        included_rows = self.store.recent_observations(
            20, exclude_worlds=SYNTHETIC_WORLDS,
            include_synthetic_sessions=True)
        self.assertEqual({r["id"] for r in included_rows},
                         {real_web, synth_web, synth_local})
        all_rows = self.store.recent_observations(
            20, exclude_mock=False, exclude_worlds=(),
            include_synthetic_sessions=True)
        self.assertEqual({r["id"] for r in all_rows},
                         {real_web, synth_web, synth_local, synth_world, mock_web})
        self.assertEqual(
            [(r["world"], r["action"], r["n"]) for r in
             self.store.recent_activity(5, exclude_worlds=SYNTHETIC_WORLDS)],
            [("web", "fetch", 1)])
        breakdown = self.store.source_breakdown(
            exclude_worlds=SYNTHETIC_WORLDS)
        self.assertEqual({item["domain"] for item in breakdown["domains"]},
                         {"real.example"})
        wider = self.store.source_breakdown(
            exclude_worlds=SYNTHETIC_WORLDS,
            include_synthetic_sessions=True)
        self.assertEqual({item["domain"] for item in wider["domains"]},
                         {"real.example", "synthmode.example"})

        # Stats: include_synthetic restores both synthetic worlds and sessions;
        # raw restores everything.
        default = self.store.stats()
        self.assertEqual(default["sessions"], 1)
        self.assertEqual(default["observations"], 1)
        self.assertEqual(default["excluded"]["synthetic_sessions"], 1)
        self.assertEqual(default["excluded"]["synthetic_session_observations"], 3)
        synthetic = self.store.stats(include_synthetic=True)
        self.assertEqual(synthetic["sessions"], 2)
        self.assertEqual(synthetic["observations"], 4)
        raw = self.store.stats(raw=True)
        self.assertEqual(raw["sessions"], 3)
        self.assertEqual(raw["observations"], 5)

        # Notes/questions/episodes/artifacts/predictions from the synthetic
        # session are hidden from default research reads and search.
        real_note = self.store.add_note(
            session_id=real, text="real frequency note")
        synth_note = self.store.add_note(
            session_id=synth, text="synthetic frequency note")
        real_q = self.store.add_question(session_id=real, text="real question")
        synth_q = self.store.add_question(
            session_id=synth, text="synthetic question")
        real_art = self.store.add_artifact(
            session_id=real, name="real.txt", path="lab/real.txt", hash="h",
            size=1)
        synth_art = self.store.add_artifact(
            session_id=synth, name="synth.txt", path="lab/synth.txt", hash="h",
            size=1)
        real_ep = self.store.add_episode(
            session_id=real, title="Real episode", summary="real")
        synth_ep = self.store.add_episode(
            session_id=synth, title="Synthetic episode", summary="synthetic")
        self.assertEqual(
            [r["id"] for r in self.store.search("frequency")], [real_note])
        hits = self.store.search("frequency", include_synthetic=True,
                                 include_mock=True)
        self.assertEqual({r["id"] for r in hits}, {real_note, synth_note})
        self.assertEqual(
            [r["id"] for r in self.store.recent_episodes(10)], [real_ep])
        self.assertEqual(
            {r["id"] for r in self.store.recent_episodes(
                10, include_synthetic_sessions=True)},
            {real_ep, synth_ep})
        self.assertEqual(
            [r["id"] for r in self.store.list_artifacts(10)], [real_art])
        self.assertEqual(
            {r["id"] for r in self.store.list_artifacts(
                10, include_synthetic_sessions=True)},
            {real_art, synth_art})
        self.assertEqual(
            [r["id"] for r in self.store.recent_artifacts(10)], [real_art])
        self.assertEqual(
            {r["id"] for r in self.store.recent_artifacts(
                10, include_synthetic_sessions=True)},
            {real_art, synth_art})
        self.assertEqual(
            self.store.registered_artifact_paths(), {"lab/real.txt"})
        self.assertEqual(
            self.store.registered_artifact_paths(
                include_synthetic_sessions=True),
            {"lab/real.txt", "lab/synth.txt"})
        synth_pred = self.store.add_prediction(
            session_id=synth, target={"kind": "experiment"},
            expected={"kind": "numeric", "value": 1.0}, tolerance=0.1)
        self.assertEqual(self.store.unresolved_predictions(), [])
        self.assertEqual(
            [p["id"] for p in self.store.unresolved_predictions(
                include_synthetic=True)], [synth_pred])

        # Status: evidence, questions and last_action are all research-scoped.
        self.store.next_step(real, "model", "real_turn", "completed")
        self.store.next_step(synth, "model", "synthetic_turn", "completed")
        self.store.next_step(mock, "model", "mock_turn", "completed")
        status = build_status(self.paths, self.store, state="idle")
        self.assertEqual(status["last_action"]["kind"], "real_turn")
        self.assertEqual([q["id"] for q in status["open_questions"]], [real_q])
        self.assertEqual(status["evidence_balance"], {"external": 1})
        self.assertEqual(status["counts"]["observations"], 1)
        self.assertEqual(
            status["research_scope"]["excluded"]["synthetic_sessions"], 1)
        synthetic_status = build_status(
            self.paths, self.store, state="idle", include_synthetic=True)
        self.assertEqual(synthetic_status["last_action"]["kind"],
                         "synthetic_turn")
        self.assertEqual({q["id"] for q in synthetic_status["open_questions"]},
                         {real_q, synth_q})
        self.assertEqual(synthetic_status["evidence_balance"],
                         {"external": 1, "harness": 3})
        self.assertEqual(synthetic_status["counts"]["observations"], 4)
        raw_status = build_status(
            self.paths, self.store, state="idle", include_mock=True)
        self.assertEqual(raw_status["last_action"]["kind"], "mock_turn")

    def test_legacy_model_meta_mock_is_research_excluded(self):
        real = self.store.create_session(
            mode="open", trigger="cli", config_json="{}",
            model_meta_json=util.dumps({"kind": "llama"}), budget_json="{}")
        # Legacy scripted session: trigger is not 'mock', only model_meta says
        # mock, exactly what the provenance classifier labels mock.
        legacy = self.store.create_session(
            mode="open", trigger="cli", config_json="{}",
            model_meta_json=util.dumps({"kind": "mock", "model": "scripted"}),
            budget_json="{}")
        real_obs = self.store.add_observation(
            session_id=real, world="web", action="fetch", action_json={},
            content="real legacy evidence", features={},
            source="https://real.example/legacy", trust="external")
        legacy_obs = self.store.add_observation(
            session_id=legacy, world="web", action="fetch", action_json={},
            content="legacy mock evidence", features={},
            source="https://legacy.example/legacy", trust="external")
        real_note = self.store.add_note(session_id=real, text="real needle")
        legacy_note = self.store.add_note(
            session_id=legacy, text="legacy needle")
        real_q = self.store.add_question(session_id=real, text="real question")
        legacy_q = self.store.add_question(
            session_id=legacy, text="legacy question")
        real_art = self.store.add_artifact(
            session_id=real, name="real.txt", path="lab/real-legacy.txt",
            hash="h", size=1)
        legacy_art = self.store.add_artifact(
            session_id=legacy, name="legacy.txt", path="lab/legacy.txt",
            hash="h", size=1)
        legacy_pred = self.store.add_prediction(
            session_id=legacy, target={"kind": "experiment"},
            expected={"kind": "numeric", "value": 1.0}, tolerance=0.1)
        self.store.next_step(real, "model", "real_turn", "completed")
        self.store.next_step(legacy, "model", "legacy_turn", "completed")

        self.assertEqual(
            [r["id"] for r in self.store.recent_observations(20)],
            [real_obs])
        self.assertEqual(
            {r["id"] for r in self.store.recent_observations(
                20, exclude_mock=False)},
            {real_obs, legacy_obs})
        self.assertEqual(
            [r["id"] for r in self.store.search("needle")], [real_note])
        self.assertEqual(
            {r["id"] for r in self.store.search("needle", include_mock=True)},
            {real_note, legacy_note})
        default = self.store.stats()
        self.assertEqual(default["sessions"], 1)
        self.assertEqual(default["observations"], 1)
        self.assertEqual(default["excluded"]["mock_sessions"], 1)
        self.assertEqual(default["excluded"]["mock_observations"], 1)
        included = self.store.stats(include_mock=True)
        self.assertEqual(included["sessions"], 2)
        self.assertEqual(included["observations"], 2)
        self.assertEqual(
            [r["id"] for r in self.store.list_artifacts(10)], [real_art])
        self.assertEqual(
            {r["id"] for r in self.store.list_artifacts(10, exclude_mock=False)},
            {real_art, legacy_art})
        self.assertEqual(self.store.unresolved_predictions(), [])
        self.assertEqual(
            [p["id"] for p in self.store.unresolved_predictions(
                include_mock=True)], [legacy_pred])

        status = build_status(self.paths, self.store, state="idle")
        self.assertEqual(status["last_action"]["kind"], "real_turn")
        self.assertEqual([q["id"] for q in status["open_questions"]], [real_q])
        self.assertEqual(status["counts"]["sessions"], 1)
        raw_status = build_status(
            self.paths, self.store, state="idle", include_mock=True)
        self.assertEqual(raw_status["last_action"]["kind"], "legacy_turn")
        self.assertEqual({q["id"] for q in raw_status["open_questions"]},
                         {real_q, legacy_q})

        # json_extract is preferred when available; the LIKE fallback matches
        # both compact and spaced serialisations.
        old = db_module._JSON_EXTRACT_AVAILABLE
        try:
            db_module._JSON_EXTRACT_AVAILABLE = True
            self.assertIn("json_extract", db_module._legacy_mock_sql())
            db_module._JSON_EXTRACT_AVAILABLE = False
            fallback = db_module._legacy_mock_sql()
            self.assertIn("LIKE", fallback)
            spaced = self.store.create_session(
                mode="open", trigger="cli", config_json="{}",
                model_meta_json='{"kind": "mock"}', budget_json="{}")
            matched = {
                row["id"] for row in self.store.all(
                    "SELECT id FROM sessions WHERE "
                    + db_module._legacy_mock_sql())}
            self.assertEqual(matched, {legacy, spaced})
        finally:
            db_module._JSON_EXTRACT_AVAILABLE = old

        # Evidence-id helpers for the tools stream's validation.
        experiment = self.store.add_experiment(
            session_id=real, title="legacy check", entrypoint="main.py",
            frozen_dir="lab/experiments/legacy-check", code_hash="deadbeef")
        episode = self.store.add_episode(
            session_id=real, title="Real episode", summary="real")
        self.assertTrue(self.store.observation_exists(real_obs))
        self.assertTrue(self.store.episode_exists(episode))
        self.assertTrue(self.store.experiment_exists(experiment))
        self.assertFalse(self.store.observation_exists("OBS-missing"))
        self.assertFalse(self.store.episode_exists("EP-missing"))
        self.assertFalse(self.store.experiment_exists("EXP-missing"))

    # --------------------------------------------------------- addendum items
    def test_unresolved_predictions_cross_session_and_resolution(self):
        session_a = self.store.create_session(
            mode="open", trigger="cli", config_json="{}",
            model_meta_json="{}", budget_json="{}")
        session_b = self.store.create_session(
            mode="open", trigger="cli", config_json="{}",
            model_meta_json="{}", budget_json="{}")
        pid = self.store.add_prediction(
            session_id=session_a, target={"kind": "experiment"},
            expected={"kind": "numeric", "value": 1.0}, tolerance=0.1)
        self.assertEqual([p["id"] for p in self.store.unresolved_predictions()],
                         [pid])
        self.assertEqual(
            [p["id"] for p in self.store.unresolved_predictions(session_a)], [pid])
        self.assertEqual(self.store.unresolved_predictions(session_b), [])
        # Resolution does not scope to the calling session.
        out = self.store.resolve_prediction(pid, 1.05)
        self.assertTrue(out["success"])
        self.assertEqual(self.store.unresolved_predictions(), [])

    def test_create_confirmatory_experiment_is_atomic_and_resolvable(self):
        result = self.store.create_confirmatory_experiment(
            session_id=None, title="Pre-registered test", entrypoint="run.py",
            frozen_dir="lab/experiments/EXP-1", code_hash="hash",
            target={"kind": "experiment", "metric": "mae"},
            expected={"kind": "numeric", "value": 0.5}, tolerance=0.1)
        eid, pid = result["experiment_id"], result["prediction_id"]
        exp = self.store.get_experiment(eid)
        self.assertEqual(exp["prediction_id"], pid)
        pred = self.store.one("SELECT * FROM predictions WHERE id=?", (pid,))
        target = util.loads(pred["target_json"], {})
        self.assertEqual(target["experiment_id"], eid)
        self.assertEqual(target["metric"], "mae")
        self.assertEqual(util.loads(pred["context_json"], {}),
                         {"experiment_id": eid})
        self.assertEqual(pred["target_key"], util.dumps({"experiment_id": eid}))
        # Immediately resolvable.
        self.assertTrue(self.store.resolve_prediction(pid, 0.55)["success"])
        # Rollback: a non-serializable target fails after the experiment insert
        # in the same transaction, so neither row survives.
        before = int(self.store.one(
            "SELECT COUNT(*) AS n FROM experiments")["n"])
        with self.assertRaises(TypeError):
            self.store.create_confirmatory_experiment(
                session_id=None, title="bad", entrypoint="run.py",
                frozen_dir="lab/experiments/EXP-bad", code_hash="hash",
                target={"kind": "experiment", "bad": {1, 2}},
                expected={"kind": "numeric", "value": 1.0},
                experiment_id="EXP-bad")
        self.assertEqual(int(self.store.one(
            "SELECT COUNT(*) AS n FROM experiments")["n"]), before)
        self.assertIsNone(self.store.get_experiment("EXP-bad"))

    def test_link_prediction_to_experiment_integrity(self):
        eid = self.store.add_experiment(
            session_id=None, title="linked", entrypoint="run.py",
            frozen_dir="lab/experiments/EXP-link", code_hash="hash")
        pid = self.store.add_prediction(
            session_id=None, target={"kind": "experiment", "metric": "mae"},
            expected={"kind": "numeric", "value": 1.0})
        linked = self.store.link_prediction_to_experiment(pid, eid)
        self.assertEqual(linked, {"prediction_id": pid, "experiment_id": eid})
        self.assertEqual(self.store.get_experiment(eid)["prediction_id"], pid)
        pred = self.store.one(
            "SELECT target_json,context_json FROM predictions WHERE id=?", (pid,))
        self.assertEqual(util.loads(pred["target_json"], {})["experiment_id"], eid)
        self.assertEqual(util.loads(pred["context_json"], {})["experiment_id"], eid)
        with self.assertRaises(KeyError):
            self.store.link_prediction_to_experiment("P-missing", eid)
        with self.assertRaises(KeyError):
            self.store.link_prediction_to_experiment(pid, "EXP-missing")
        other = self.store.add_experiment(
            session_id=None, title="other", entrypoint="run.py",
            frozen_dir="lab/experiments/EXP-other", code_hash="hash")
        with self.assertRaises(ValueError):
            self.store.link_prediction_to_experiment(pid, other)

    # ------------------------------------------- resolution integrity (v2)
    def _observation_prediction(self, *, session_id=None, context=None,
                                expected_value=1.0, tolerance=0.1):
        return self.store.add_prediction(
            session_id=session_id,
            target={"kind": "observation", "world": "synthetic",
                    "action": "probe", "params": {"x": 0.5}, "feature": "y1"},
            expected={"kind": "numeric", "value": expected_value},
            tolerance=tolerance, context=context)

    def test_resolution_is_immutable_and_records_provenance(self):
        session_a = self.store.create_session(
            mode="open", trigger="cli", config_json="{}",
            model_meta_json="{}", budget_json="{}")
        session_b = self.store.create_session(
            mode="open", trigger="cli", config_json="{}",
            model_meta_json="{}", budget_json="{}")
        pid = self._observation_prediction(session_id=session_a)
        obs = self.store.add_observation(
            session_id=session_b, world="synthetic", action="probe",
            action_json={"x": 0.5}, content="evidence", features={"y1": 1.05})
        out = self.store.resolve_prediction(
            pid, 1.05, observation_id=obs, resolved_by_session_id=session_b,
            note="cross-session verification")
        self.assertTrue(out["success"])
        self.assertEqual(out["resolved_by_kind"], "observation")
        self.assertEqual(out["resolved_by_id"], obs)
        self.assertEqual(out["resolved_session_id"], session_b)
        self.assertEqual(out["resolution_note"], "cross-session verification")
        row = self.store.one("SELECT * FROM predictions WHERE id=?", (pid,))
        self.assertEqual(row["resolved"], 1)
        self.assertEqual(row["resolved_by_kind"], "observation")
        self.assertEqual(row["resolved_by_id"], obs)
        self.assertEqual(row["resolved_session_id"], session_b)
        self.assertEqual(row["resolution_note"], "cross-session verification")
        self.assertIsNotNone(row["resolved_at"])
        snapshot = dict(row)
        # Immutable: explicit and auto-match paths both reject a second attempt
        # and leave the historical row untouched.
        with self.assertRaises(ValueError):
            self.store.resolve_prediction(pid, 99.0)
        with self.assertRaises(ValueError):
            self.store.match_prediction(pid, observation_id=obs)
        self.assertEqual(
            self.store.one("SELECT * FROM predictions WHERE id=?", (pid,)),
            snapshot)

    def test_resolution_rejects_evidence_predating_prediction(self):
        pid = self._observation_prediction()
        obs = self.store.add_observation(
            session_id=None, world="synthetic", action="probe",
            action_json={"x": 0.5}, content="stale", features={"y1": 1.0})
        self.store.connect().execute(
            "UPDATE observations SET created_at=? WHERE id=?",
            ("2000-01-01T00:00:00+00:00", obs))
        with self.assertRaisesRegex(ValueError, "predates"):
            self.store.resolve_prediction(pid, 1.0, observation_id=obs)
        with self.assertRaisesRegex(ValueError, "predates"):
            self.store.match_prediction(pid, observation_id=obs)
        self.assertEqual(
            self.store.one("SELECT resolved FROM predictions WHERE id=?",
                           (pid,))["resolved"], 0)

    def test_match_prediction_rejects_incompatible_context(self):
        pid = self._observation_prediction(context={
            "world": "synthetic", "action": "probe", "params": {"x": 0.5},
            "instrument_version": "v2", "dataset_id": "D2",
        })
        stale_instrument = self.store.add_observation(
            session_id=None, world="synthetic", action="probe",
            action_json={"x": 0.5}, content="other instrument",
            features={"y1": 1.0, "instrument_version": "v1",
                      "dataset_id": "D2"})
        with self.assertRaisesRegex(ValueError, "instrument_version"):
            self.store.match_prediction(pid, observation_id=stale_instrument)
        wrong_dataset = self.store.add_observation(
            session_id=None, world="synthetic", action="probe",
            action_json={"x": 0.5}, content="other dataset",
            features={"y1": 1.0, "instrument_version": "v2",
                      "dataset_id": "D9"})
        with self.assertRaisesRegex(ValueError, "dataset_id"):
            self.store.match_prediction(pid, observation_id=wrong_dataset)
        self.assertEqual(
            self.store.one("SELECT resolved FROM predictions WHERE id=?",
                           (pid,))["resolved"], 0)

    def test_match_prediction_requires_explicit_unambiguous_evidence(self):
        pid = self._observation_prediction()
        with self.assertRaisesRegex(ValueError, "exactly one"):
            self.store.match_prediction(pid)
        obs = self.store.add_observation(
            session_id=None, world="synthetic", action="probe",
            action_json={"x": 0.5}, content="evidence", features={"y1": 1.0})
        eid = self.store.add_experiment(
            session_id=None, title="x", entrypoint="run.py",
            frozen_dir="lab/experiments/EXP-x", code_hash="h")
        run = self.store.begin_run(
            experiment_id=eid, intent_key="k", seed=1, env_hash="env",
            stdout_path="o", stderr_path="e")
        with self.assertRaisesRegex(ValueError, "exactly one"):
            self.store.match_prediction(pid, observation_id=obs,
                                        experiment_run_id=run)
        with self.assertRaisesRegex(ValueError, "not an experiment"):
            self.store.match_prediction(pid, experiment_run_id=run)

    def test_match_prediction_auto_resolves_observation(self):
        pid = self._observation_prediction()
        session = self.store.create_session(
            mode="open", trigger="cli", config_json="{}",
            model_meta_json="{}", budget_json="{}")
        obs = self.store.add_observation(
            session_id=session, world="synthetic", action="probe",
            action_json={"x": 0.5}, content="matching evidence",
            features={"y1": 1.02})
        out = self.store.match_prediction(
            pid, observation_id=obs, resolved_by_session_id=session,
            note="auto match")
        self.assertTrue(out["success"])
        self.assertAlmostEqual(out["error_value"], 0.02)
        row = self.store.one("SELECT * FROM predictions WHERE id=?", (pid,))
        self.assertEqual(row["resolved_by_kind"], "observation")
        self.assertEqual(row["resolved_by_id"], obs)
        self.assertEqual(row["resolved_session_id"], session)
        self.assertEqual(row["resolution_note"], "auto match")

    def test_match_prediction_auto_resolves_experiment_run(self):
        eid = self.store.add_experiment(
            session_id=None, title="lin", entrypoint="run.py",
            frozen_dir="lab/experiments/EXP-run", code_hash="h")
        pid = self.store.add_prediction(
            session_id=None,
            target={"kind": "experiment", "experiment_id": eid, "metric": "mae"},
            expected={"kind": "numeric", "value": 0.5}, tolerance=0.1)
        run = self.store.begin_run(
            experiment_id=eid, intent_key="k", seed=7, env_hash="env-hash",
            stdout_path="o", stderr_path="e")
        self.store.finish_run(run, exit_code=0, metrics={"mae": 0.52},
                              artifacts=[], wall_time=1.0)
        out = self.store.match_prediction(pid, experiment_run_id=run)
        self.assertTrue(out["success"])
        self.assertEqual(out["resolved_by_kind"], "experiment_run")
        self.assertEqual(out["resolved_by_id"], run)
        row = self.store.one("SELECT * FROM predictions WHERE id=?", (pid,))
        self.assertEqual(row["resolved_by_kind"], "experiment_run")

    def test_note_crud_and_session_mode_scoping(self):
        free = self.store.create_session(
            mode="free", trigger="test", config_json="{}",
            model_meta_json="{}", budget_json="{}")
        opened = self.store.create_session(
            mode="open", trigger="test", config_json="{}",
            model_meta_json="{}", budget_json="{}")
        free_note = self.store.add_note(session_id=free, text="free alpha")
        open_note = self.store.add_note(session_id=opened, text="open alpha")
        unscoped = self.store.add_note(session_id=None, text="unscoped alpha")

        all_ids = {row["id"] for row in self.store.list_notes()}
        self.assertEqual(all_ids, {free_note, open_note, unscoped})
        free_rows = self.store.list_notes(session_mode="free")
        self.assertEqual([row["id"] for row in free_rows], [free_note])
        self.assertEqual(
            [row["id"] for row in self.store.list_notes(session_mode="open")],
            [open_note])
        # Newest first within a mode.
        free_note_2 = self.store.add_note(session_id=free, text="free beta")
        self.assertEqual(
            [row["id"] for row in self.store.list_notes(session_mode="free")],
            [free_note_2, free_note])

        # Scoped edits only touch matching rows and keep FTS in sync.
        self.assertFalse(self.store.update_note(
            open_note, "changed", session_mode="free"))
        self.assertFalse(self.store.update_note(
            unscoped, "changed", session_mode="free"))
        self.assertTrue(self.store.update_note(
            free_note, "free gamma", session_mode="free"))
        self.assertEqual(
            self.store.one("SELECT text FROM notes WHERE id=?", (free_note,))["text"],
            "free gamma")
        self.assertEqual(
            {hit["id"] for hit in self.store.search("alpha")},
            {open_note, unscoped})
        self.assertEqual([hit["id"] for hit in self.store.search("gamma")], [free_note])
        self.assertEqual(self.store.search("beta", kinds=("notes",))[0]["id"],
                         free_note_2)

        # Scoped deletion hard-removes both the row and its FTS entry.
        self.assertFalse(self.store.delete_note(open_note, session_mode="free"))
        self.assertFalse(self.store.delete_note(unscoped, session_mode="free"))
        self.assertTrue(self.store.delete_note(free_note, session_mode="free"))
        self.assertIsNone(self.store.one(
            "SELECT id FROM notes WHERE id=?", (free_note,)))
        self.assertIsNone(self.store.one(
            "SELECT n_id FROM notes_fts WHERE n_id=?", (free_note,)))
        self.assertEqual(self.store.search("gamma"), [])
        self.assertIsNotNone(self.store.one(
            "SELECT id FROM notes WHERE id=?", (open_note,)))
        self.assertIsNotNone(self.store.one(
            "SELECT id FROM notes WHERE id=?", (unscoped,)))

    def test_session_provenance_round_trip(self):
        sid = self.store.add_session(
            mode="open", trigger="cli", config_json="{}",
            model_meta_json="{}", budget_json="{}", prompt_sha256="p" * 64,
            config_sha256="c" * 64, server_json={"port": 8080},
            git_commit="abc123", overrides_json={"greeting": "hi"})
        row = self.store.get_session(sid)
        self.assertEqual(row["prompt_sha256"], "p" * 64)
        self.assertEqual(row["config_sha256"], "c" * 64)
        self.assertEqual(util.loads(row["server_json"], {}), {"port": 8080})
        self.assertEqual(row["git_commit"], "abc123")
        self.assertEqual(util.loads(row["overrides_json"], {}), {"greeting": "hi"})
        # create_session accepts the same provenance kwargs.
        sid2 = self.store.create_session(
            mode="open", trigger="cli", config_json="{}",
            model_meta_json="{}", budget_json="{}", git_commit="def456")
        self.assertEqual(self.store.get_session(sid2)["git_commit"], "def456")


class FindRootTests(unittest.TestCase):
    def test_explicit_empty_root_is_honored(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(find_root(Path(tmp)), Path(tmp).resolve())

    def test_explicit_child_finds_marked_parent(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "config").mkdir()
            (root / "config" / "gochujang.toml").write_text("")
            child = root / "a" / "b"
            child.mkdir(parents=True)
            self.assertEqual(find_root(child), root.resolve())


if __name__ == "__main__":
    unittest.main()
