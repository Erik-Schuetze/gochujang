package main

import (
	"math"
	"os"
	"path/filepath"
	"strings"
	"time"
)

func stringsOf(v any) []string {
	out := []string{}
	for _, x := range list(v) {
		out = append(out, str(x))
	}
	return out
}
func needed(a Object, keys string) {
	for _, k := range strings.Fields(keys) {
		require(strings.TrimSpace(str(a[k])) != "", "%s required", k)
	}
}
func (s *session) research(name string, a Object) Object {
	var out Object
	s.transaction(func(tx *store) { out = s.change(tx, name, a) })
	return out
}
func (s *session) change(tx *store, name string, a Object) Object {
	sid := s.sid
	limit := max(1, min(200, integer(first(str(a["limit"]), "50"))))
	text := clip(strings.TrimSpace(str(a["text"])), 20000)
	const free = "session_id IN (SELECT id FROM sessions WHERE mode='free')"
	switch name {
	case "research_note", "memory_remember", "remember":
		needed(a, "text")
		for _, k := range list(a["observation_ids"]) {
			tx.need("observations", k)
		}
		key := tx.indexed("notes", "N", sid, Object{"text": text, "observation_ids": encode(a["observation_ids"])})
		return Object{"note_id": key, "memory_id": key, "created_at": tx.need("notes", key)["created_at"]}
	case "edit_memory", "forget_memory":
		key := str(a["memory_id"])
		require(tx.scalar("SELECT 1 FROM notes WHERE id=? AND "+free, key) != nil, "unknown free-session memory")
		if name == "forget_memory" {
			tx.exec("DELETE FROM notes WHERE id=?", key)
			tx.index("notes", key)
			return Object{"memory_id": key, "forgotten": true}
		}
		needed(a, "text")
		tx.exec("UPDATE notes SET text=? WHERE id=?", text, key)
		tx.index("notes", key)
		return Object{"memory_id": key, "note_id": key, "updated": true}
	case "list_memories":
		if a["kind"] == "questions" {
			rows := tx.all("SELECT id question_id,text,created_at FROM questions WHERE status='open' AND "+free+" ORDER BY rowid DESC LIMIT ?", limit)
			return Object{"questions": rows, "count": len(rows)}
		}
		rows := tx.all("SELECT id memory_id,id note_id,text,session_id,created_at FROM notes WHERE "+free+" ORDER BY rowid DESC LIMIT ?", limit)
		for _, row := range rows {
			v := str(row["text"])
			row["truncated"] = len(v) > 4000
			row["text"] = clip(v, 4000)
		}
		return Object{"memories": rows, "count": len(rows)}
	case "memory_search":
		rows := tx.search(str(a["query"]), strings.Join(stringsOf(a["kinds"]), " "), s.continuity(), limit)
		ids := []any{}
		for _, r := range rows {
			ids = append(ids, r["id"])
		}
		tx.insert("retrieval_log", Object{"session_id": sid, "query": a["query"], "created_at": now(), "result_ids_json": encode(ids)})
		return Object{"results": rows}
	case "research_question", "wonder":
		needed(a, "text")
		kind := first(str(a["kind"]), "exploratory")
		require(contains(kind, "exploratory formal"), "unknown question kind")
		origins := list(a["origin_observation_ids"])
		if kind == "formal" {
			needed(a, "measurable_outcome falsification required_evidence")
			require(len(origins) > 0, "formal question requires evidence")
		}
		for _, k := range origins {
			tx.need("observations", k)
		}
		if a["parent_id"] != nil {
			tx.need("questions", a["parent_id"])
		}
		row := fields(a, "scope measurable_outcome falsification required_evidence estimated_cost parent_id")
		row["text"] = text
		row["kind"] = kind
		row["origin_json"] = encode(Object{"observation_ids": origins})
		row["predicted_lp"] = a["predicted_learning_progress"]
		k := tx.indexed("questions", "Q", sid, row)
		return Object{"question_id": k, "kind": kind, "status": "open"}
	case "question_park", "question_conclude", "question_reopen", "question_history":
		key := a["question_id"]
		q := tx.need("questions", key)
		event := strings.TrimPrefix(name, "question_")
		if event != "history" {
			status := str(q["status"])
			target := map[string]string{"park": "parked", "conclude": "concluded", "reopen": "open"}[event]
			require(event == "park" && status == "open" || event == "conclude" && contains(status, "open parked") || event == "reopen" && status == "concluded", "invalid question transition")
			if event == "conclude" {
				needed(a, "note")
			}
			evidence := fields(a, "episode_ids experiment_ids observation_ids")
			for k, v := range evidence {
				for _, eid := range list(v) {
					tx.need(strings.TrimSuffix(k, "_ids")+"s", eid)
				}
			}
			tx.record("question_events", "QEV", "", Object{"question_id": key, "event": event, "from_status": status, "to_status": target, "note": a["note"], "evidence_json": encode(evidence)})
			tx.exec("UPDATE questions SET status=? WHERE id=?", target, key)
			q["status"] = target
		}
		history := tx.all("SELECT * FROM question_events WHERE question_id=? ORDER BY rowid", key)
		return Object{"question_id": key, "question": q, "status": q["status"], "history": history, "events": history, "latest_conclusion": tx.one("SELECT * FROM question_events WHERE question_id=? AND event='conclude' ORDER BY rowid DESC LIMIT 1", key)}
	case "research_theory", "research_revise":
		row := fields(a, "statement scope mechanism assumptions confidence question_id model_kind")
		if list(row["assumptions"]) != nil {
			row["assumptions"] = encode(row["assumptions"])
		}
		row["version"] = 1
		if name == "research_revise" {
			old := tx.need("theories", a["theory_id"])
			row = plus(fields(old, "statement scope mechanism assumptions confidence question_id model_kind"), row)
			row["supersedes"] = old["id"]
			row["version"] = integer(old["version"]) + 1
		}
		needed(row, "statement")
		if row["question_id"] != nil {
			tx.need("questions", row["question_id"])
		}
		if row["confidence"] != nil {
			require(number(row["confidence"]) >= 0 && number(row["confidence"]) <= 1, "invalid confidence")
		}
		if code := str(a["model_code"]); code != "" {
			p := "theories/" + id("model") + ".py"
			s.charge(len(code), 1)
			root := openLab(s.lab)
			defer root.Close()
			writeLab(root, p, []byte(code))
			row["model_path"] = "lab/" + p
			row["model_hash"] = hash([]byte(code))
		}
		k := tx.indexed("theories", "T", sid, row)
		if name == "research_revise" {
			tx.record("revisions", "REV", sid, Object{"theory_id": k, "from_version": integer(row["version"]) - 1, "to_version": row["version"], "reason": a["reason"]})
		}
		ids := []string{}
		for _, raw := range list(a["predictions"]) {
			ids = append(ids, tx.prediction(sid, k, row["question_id"], obj(raw)))
		}
		return Object{"theory_id": k, "prediction_ids": ids, "supersedes": row["supersedes"], "version": row["version"]}
	case "prediction_resolve":
		result := tx.resolve(sid, a)
		return Object{"prediction_id": a["prediction_id"], "resolution": result, "resolved_in_session": sid}
	case "checkpoint":
		for _, k := range list(a["artifact_ids"]) {
			tx.need("artifacts", k)
		}
		k := tx.indexed("episodes", "EP", sid, Object{"title": a["title"], "summary": a["summary"], "outcome": a["outcome"], "tags": strings.Join(stringsOf(a["tags"]), ","), "artifacts_json": encode(a["artifact_ids"]), "causal_summary": a["next_steps"]})
		return Object{"episode_id": k}
	}
	check(os.ErrInvalid)
	return nil
}
func (tx *store) prediction(sid string, tid, qid any, p Object) string {
	t, e := obj(p["target"]), obj(p["expected"])
	require(t != nil && e != nil, "prediction needs target and expected")
	switch t["kind"] {
	case "observation":
		needed(t, "feature world action")
	case "experiment", "experiment_run":
		needed(t, "metric experiment_id")
	default:
		require(false, "invalid prediction kind")
	}
	switch str(e["kind"]) {
	case "", "numeric":
		_, ok := e["value"].(float64)
		require(ok, "numeric expectation required")
	case "categorical":
		needed(e, "value")
	case "probability":
		v := number(first(str(e["p"]), str(p["probability"]), "-1"))
		require(v >= 0 && v <= 1, "probability out of range")
	default:
		require(false, "invalid expectation")
	}
	require(number(p["tolerance"]) >= 0, "negative tolerance")
	return tx.record("predictions", "P", sid, Object{"theory_id": tid, "question_id": qid, "target_json": encode(t), "expected_json": encode(e), "target_key": encode(fields(t, "world action params experiment_id")), "context_json": encode(fields(t, "world action params experiment_id")), "is_heldout": yes(p["is_heldout"]), "probability": p["probability"], "tolerance": p["tolerance"]})
}
func matches(expected, actual Object) bool {
	for k, v := range expected {
		got, ok := actual[k]
		if !ok {
			return false
		}
		if obj(v) != nil {
			if !matches(obj(v), obj(got)) {
				return false
			}
		} else if encode(v) != encode(got) {
			return false
		}
	}
	return true
}
func timestamp(v any) time.Time { return must(time.Parse(time.RFC3339Nano, str(v))) }
func (tx *store) resolve(sid string, a Object) Object {
	key := a["prediction_id"]
	p := tx.need("predictions", key)
	require(!yes(p["resolved"]), "already resolved")
	target := obj(decode(str(p["target_json"])))
	e := obj(decode(str(p["expected_json"])))
	oid, rid := a["observation_id"], a["experiment_run_id"]
	require((oid == nil) != (rid == nil), "select one evidence record")
	var value, when any
	var evidence Object
	kind, eid := "observation", oid
	if oid != nil {
		o := tx.need("observations", oid)
		when = o["created_at"]
		evidence = plus(o, Object{"params": decode(str(o["action_json"]))})
		require(target["kind"] == "observation" && matches(fields(target, "world action params"), evidence), "observation context mismatch")
		value = obj(decode(str(o["features_json"])))[str(target["feature"])]
	} else {
		kind, eid = "experiment_run", rid
		r := tx.need("experiment_runs", rid)
		when = r["started_at"]
		evidence = r
		require(contains(str(target["kind"]), "experiment experiment_run") && target["experiment_id"] == r["experiment_id"] && r["status"] == "completed", "experiment context mismatch")
		value = obj(decode(str(r["metrics_json"])))[str(target["metric"])]
	}
	require(value != nil && !timestamp(when).Before(timestamp(p["created_at"])), "missing or earlier evidence")
	ctx := obj(decode(str(p["context_json"])))
	require(matches(fields(ctx, "world action params experiment_id"), evidence), "prediction context mismatch")
	var score float64
	var brier any
	var success bool
	metric := first(str(e["kind"]), "numeric")
	switch metric {
	case "numeric":
		v, ok := value.(float64)
		require(ok, "numeric evidence required")
		score = math.Abs(v - number(e["value"]))
		metric = "mae"
		success = p["tolerance"] == nil || score <= number(p["tolerance"])
	case "categorical":
		success = str(value) == str(e["value"])
		if !success {
			score = 1
		}
	case "probability":
		prob := number(first(str(e["p"]), str(p["probability"]), ".5"))
		outcome := 0.
		if yes(value) || number(value) != 0 {
			outcome = 1
		}
		score = math.Pow(prob-outcome, 2)
		brier = score
		metric = "brier"
		success = (prob >= .5) == (outcome == 1)
	default:
		require(false, "invalid prediction")
	}
	at := now()
	tx.exec("UPDATE predictions SET resolved=1,resolved_at=?,error_kind=?,error_value=?,brier=?,resolved_by_kind=?,resolved_by_id=?,resolved_session_id=?,resolution_note=? WHERE id=?", at, metric, score, brier, kind, eid, sid, a["note"], key)
	if !success {
		tx.record("surprises", "SUP", str(p["session_id"]), Object{"prediction_id": key, "expected_json": p["expected_json"], "observed_json": encode(value), "error_value": score})
	}
	return Object{"prediction_id": key, "success": success, "error_kind": metric, "error_value": score, "brier": brier, "resolved_at": at, "resolved_by_kind": kind, "resolved_by_id": eid, "resolved_session_id": sid, "resolution_note": a["note"]}
}
func (s *session) autoResolve(kind, key string) []Object {
	results := []Object{}
	for _, p := range s.all("SELECT id FROM predictions WHERE resolved=0 AND session_id=?", s.sid) {
		var result Object
		err := attempt(func() {
			s.transaction(func(tx *store) { result = tx.resolve(s.sid, Object{"prediction_id": p["id"], kind + "_id": key}) })
		})
		if err == nil {
			results = append(results, result)
		}
	}
	return results
}
func (s *session) experiment(name string, a Object) Object {
	if name == "experiment_propose" {
		code := []byte(str(a["code"]))
		if path := str(a["code_path"]); path != "" {
			require(len(code) == 0, "choose code or code_path")
			code = readLab(s.lab, relative(path), 5<<20, false)
		}
		require(len(code) > 0, "experiment code required")
		s.charge(len(code), 1)
		k := id("EXP")
		p := "experiments/" + k
		entry := first(str(a["entrypoint"]), "main.py")
		require(relative(entry) == filepath.Base(entry) && entry != "." && !strings.Contains(entry, "/"), "invalid entrypoint")
		mode := first(str(a["mode"]), "exploratory")
		require(contains(mode, "exploratory confirmatory"), "invalid experiment mode")
		row := plus(fields(a, "title protocol theory_id question_id prediction_id"), Object{"id": k, "entrypoint": entry, "mode": mode, "criteria_json": encode(a["criteria"]), "code_hash": hash(code), "frozen_dir": "state/" + p})
		s.transaction(func(tx *store) {
			if a["question_id"] != nil {
				tx.need("questions", a["question_id"])
			}
			if a["theory_id"] != nil {
				tx.need("theories", a["theory_id"])
			}
			if mode == "confirmatory" {
				pred := obj(a["prediction"])
				t := obj(pred["target"])
				require(t != nil && t["kind"] == "experiment" && t["experiment_id"] == nil && a["prediction_id"] == nil, "confirmatory experiment needs an inline prediction")
				t["experiment_id"] = k
				row["prediction_id"] = tx.prediction(s.sid, a["theory_id"], a["question_id"], pred)
			}
			if a["prediction_id"] != nil {
				tx.need("predictions", a["prediction_id"])
			}
			tx.record("experiments", "EXP", s.sid, row)
			atomic(s.state(p+"/"+entry), code)
		})
		return Object{"experiment_id": k, "code_hash": row["code_hash"], "prediction_id": row["prediction_id"], "status": "frozen"}
	}
	key := str(a["experiment_id"])
	row := s.need("experiments", key)
	require(filepath.Base(key) == key && strings.HasPrefix(key, "EXP-"), "invalid experiment")
	if name == "experiment_conclude" {
		s.exec("UPDATE experiments SET conclusion=?,status='concluded' WHERE id=?", a["conclusion"], key)
		return Object{"experiment_id": key, "status": "concluded"}
	}
	if prev := s.one("SELECT * FROM experiment_runs WHERE experiment_id=? AND status='completed' ORDER BY rowid DESC LIMIT 1", key); prev != nil {
		return plus(obj(decode(str(row["result_json"]))), Object{"cached": true, "run_id": prev["id"], "experiment_id": key})
	}
	require(s.experiments < integer(s.section("budgets")["experiments_hard"]) && !s.jobRunning(), "experiment budget exhausted")
	entry := str(row["entrypoint"])
	base := s.state("experiments/" + key)
	code := readLab(base, relative(entry), 5<<20, false)
	require(hash(code) == row["code_hash"], "frozen code hash mismatch")
	s.experiments++
	work := must(os.MkdirTemp(base, "work-"))
	defer os.RemoveAll(work)
	atomic(filepath.Join(work, entry), code)
	rid := s.record("experiment_runs", "RUN", "", Object{"experiment_id": key, "started_at": now(), "intent_key": digest([]any{key, row["code_hash"]}), "seed": 0})
	defer s.exec("UPDATE experiment_runs SET status='failed',ended_at=?,intent_key=NULL WHERE id=? AND status='running'", now(), rid)
	mounts(work)
	before := inspect(work)
	maxB, maxF := s.limits()
	var result Object
	if s.opt.mock && hash(code) == hash([]byte(str(obj(obj(list(list(asset("demo"))[4])[0])["arguments"])["code"]))) {
		// The trusted plumbing fixture is deterministic and needs no guest runtime.
		metrics := Object{"n": 5, "mae": 0, "values": []float64{-.4, .4, -1.36, 1.36, 0}, "spread": 2.72}
		save(filepath.Join(work, "result.json"), metrics)
		save(filepath.Join(work, "summary.json"), Object{"result": metrics, "note": "deterministic plumbing check; not a substantive finding"})
		result = Object{"exit_code": 0, "stdout": encode(metrics), "stderr": "", "wall_time": 0}
	} else {
		result = s.sandbox(s.ctx, work, []string{str(s.section("sandbox")["python"]), "-I", "-B", "/" + entry}, number(a["timeout_s"]), false, before, maxB, maxF)
	}
	n, count, changed := delta(before, inspect(work))
	s.charge(n, count)
	require(n <= maxB && count <= maxF, "experiment quota exceeded")
	metrics := obj(decode(str(result["stdout"])))
	if exists(filepath.Join(work, "result.json")) {
		metrics = obj(decode(string(readLab(work, "result.json", 1<<20, false))))
	}
	artifacts := []Object{}
	for _, p := range changed {
		if p != entry {
			artifacts = append(artifacts, s.register(work, p, "experiments/"+key+"/"+p, "experiment_run", nil))
		}
	}
	verdicts := []Object{}
	for _, raw := range list(decode(str(row["criteria_json"]))) {
		c := obj(raw)
		v := metrics[str(c["metric"])]
		x, y := number(v), number(c["value"])
		pass := map[string]bool{"<": x < y, "<=": x <= y, "==": x == y, ">=": x >= y, ">": x > y, "!=": x != y}[str(c["op"])]
		verdicts = append(verdicts, plus(c, Object{"actual": v, "ok": v != nil && pass, "passed": v != nil && pass}))
	}
	status := "completed"
	if integer(result["exit_code"]) != 0 {
		status = "failed"
	}
	out := plus(result, Object{"experiment_id": key, "run_id": rid, "status": status, "metrics": metrics, "criteria": verdicts, "artifacts": artifacts})
	for _, stream := range []string{"stdout", "stderr"} {
		atomic(filepath.Join(base, rid+"."+stream), []byte(str(result[stream])))
	}
	path := "state/experiments/" + key + "/" + rid
	s.transaction(func(tx *store) {
		tx.exec("UPDATE experiment_runs SET ended_at=?,exit_code=?,stdout_path=?,stderr_path=?,stdout_sha=?,metrics_json=?,artifacts_json=?,wall_time=?,status=?,intent_key=CASE WHEN ?='failed' THEN NULL ELSE intent_key END WHERE id=?", now(), result["exit_code"], path+".stdout", path+".stderr", hash([]byte(str(result["stdout"]))), encode(metrics), encode(artifacts), result["wall_time"], status, status, rid)
		tx.exec("UPDATE experiments SET result_json=?,status=? WHERE id=?", encode(out), status, key)
	})
	out["predictions_resolved"] = s.autoResolve("experiment_run", rid)
	return out
}
