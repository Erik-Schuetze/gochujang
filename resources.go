package main

import (
	"net/url"
	"path/filepath"
	"slices"
	"strings"
	"time"
)

const provenance = `CASE WHEN ` + mockSQL + ` THEN 'mock' WHEN mode='synthetic' OR trigger='calibration' THEN 'calibration' WHEN json_valid(model_meta_json) AND json_extract(model_meta_json,'$.kind')='llama' THEN 'real' ELSE 'unknown' END`

var filters = obj(asset("filters"))

func singular(table string) string {
	if table == "theories" {
		return "theory"
	}
	if table == "retrieval_log" {
		return "retrieval"
	}
	return strings.TrimSuffix(table, "s")
}
func public(v any) any {
	switch x := v.(type) {
	case Object:
		out := Object{}
		for k, y := range x {
			if secretKey.MatchString(k) || contains(strings.ToLower(k), "argv cmdline command_line env environment") {
				continue
			}
			if s, ok := y.(string); ok && contains(k, "binary path model_path executable template") && strings.Contains(s, "/") {
				y = filepath.Base(s)
			}
			out[k] = public(y)
		}
		return out
	case []any:
		for i, y := range x {
			x[i] = public(y)
		}
		return x
	case string:
		if strings.HasPrefix(x, "https://") || strings.HasPrefix(x, "http://") {
			return x
		}
		return hostPath.ReplaceAllString(x, " [redacted]")
	default:
		return v
	}
}
func serialize(table string, row Object) Object {
	if row == nil {
		return nil
	}
	out := Object{"object": singular(table)}
	for k, v := range row {
		switch {
		case strings.HasSuffix(k, "_json") || contains(k, "observation_ids prediction_error_ids"):
			k = strings.TrimSuffix(k, "_json")
			if k == "action" && table == "observations" {
				k = "params"
			}
			v = decode(str(v))
			if table == "sessions" {
				v = public(v)
			}
		case contains(k, "is_heldout resolved chosen used helped owned ok"):
			if v != nil {
				v = yes(v)
			}
		case k == "tags":
			tags := []string{}
			for _, tag := range strings.Split(str(v), ",") {
				if strings.TrimSpace(tag) != "" {
					tags = append(tags, strings.TrimSpace(tag))
				}
			}
			v = tags
		}
		out[k] = v
	}
	if table == "sessions" {
		kind := str(obj(out["model_meta"])["kind"])
		p := "unknown"
		switch {
		case out["trigger"] == "mock" || kind == "mock":
			p = "mock"
		case out["mode"] == "synthetic" || out["trigger"] == "calibration":
			p = "calibration"
		case kind == "llama":
			p = "real"
		}
		out["provenance"] = p
	}
	if row["started_at"] != nil {
		out["duration_seconds"] = nil
		if row["ended_at"] != nil {
			_ = attempt(func() {
				out["duration_seconds"] = max(0, timestamp(row["ended_at"]).Sub(timestamp(row["started_at"])).Seconds())
			})
		}
	}
	return out
}
func serializeMany(table string, rows []Object) []Object {
	out := []Object{}
	for _, r := range rows {
		out = append(out, serialize(table, r))
	}
	return out
}
func (v *requestView) item(table string, row Object, detail bool) Object {
	if row == nil {
		return nil
	}
	out := serialize(table, row)
	k := row["id"]
	switch table {
	case "steps":
		if detail {
			out["detail_is_model_text"] = row["phase"] == "model"
		}
		if !detail {
			delete(out, "detail")
		}
	case "observations":
		out["sources"] = v.all("SELECT * FROM observation_sources WHERE observation_id=? ORDER BY rank,id", k)
	case "questions":
		if detail {
			events := serializeMany("question_events", v.all("SELECT * FROM question_events WHERE question_id=? ORDER BY rowid", k))
			conclusions := []Object{}
			out["latest_conclusion"] = nil
			for _, e := range events {
				if e["event"] == "conclude" {
					conclusions = append(conclusions, e)
					out["latest_conclusion"] = e
				}
			}
			out["conclusions"] = conclusions
			out["status_history"] = events
			out["lifecycle_events"] = events
		}
	case "predictions":
		exps := serializeMany("experiments", v.all("SELECT * FROM experiments WHERE prediction_id=?", k))
		ids := []any{}
		for _, e := range exps {
			ids = append(ids, e["id"])
		}
		out["preregistered"] = len(ids) > 0
		out["experiment_ids"] = ids
		if detail {
			out["experiments"] = exps
		}
	case "experiments":
		if detail {
			pred := serialize("predictions", v.get("predictions", row["prediction_id"]))
			out["prediction"] = pred
			out["preregistered"] = pred != nil
		}
	case "artifacts":
		_, typ, ok := v.artifact(row)
		file := Object{"retrievable": ok, "content_type": typ, "content_url": nil, "size": row["size"], "sha256": row["hash"]}
		if ok {
			file["content_url"] = "/v1/artifacts/" + url.PathEscape(str(k)) + "/content"
		}
		out["file"] = file
		out["retrievable"] = ok
		out["content_url"] = file["content_url"]
	}
	return out
}
func (v *requestView) scopeInfo() Object {
	return Object{"include_mock": v.mock, "include_synthetic": v.synth, "raw": v.raw}
}

const scopeParams = "include_mock include_synthetic raw"

func (v *requestView) route(parts []string, q url.Values) Object {
	name := parts[0]
	table := strings.ReplaceAll(name, "-", "_")
	if table == "activity" {
		table = "steps"
	}
	if len(parts) == 3 && name == "questions" && parts[2] == "thread" {
		only(q, scopeParams)
		return v.thread(parts[1])
	}
	if len(parts) == 2 && name == "memory" && parts[1] == "search" {
		only(q, scopeParams+" q kinds limit")
		text := q.Get("q")
		bad(strings.TrimSpace(text) != "", "query required")
		kinds := q.Get("kinds")
		for _, kind := range strings.Fields(strings.ReplaceAll(kinds, ",", " ")) {
			bad(indexFields[kind] != "", "unknown memory kind")
		}
		limit := intParam(q, "limit", 20, 1, 100)
		items := []Object{}
		for t := range indexFields {
			if kinds != "" && !contains(t, strings.ReplaceAll(kinds, ",", " ")) {
				continue
			}
			for _, r := range v.search(text, t, v.scope(t), limit) {
				item := serialize(t, r)
				item["memory_kind"] = t
				item["snippet"] = clip(first(str(item["text"]), str(item["summary"]), str(item["content"]), str(item["statement"])), 160)
				items = append(items, item)
			}
		}
		slices.SortStableFunc(items, func(a, b Object) int {
			if number(a["score"]) < number(b["score"]) {
				return -1
			}
			if number(a["score"]) > number(b["score"]) {
				return 1
			}
			return 0
		})
		return Object{"object": "memory_search", "items": items[:min(limit, len(items))], "limit": limit, "terms": terms.FindAllString(text, 16), "query": text, "scope": v.scopeInfo()}
	}
	if filters[table] != nil || name == "threads" {
		if len(parts) == 1 {
			return v.collection(table, q)
		}
		found(len(parts) == 2 && name != "threads")
		only(q, "")
		item := v.item(table, v.get(table, parts[1]), true)
		found(item != nil)
		return item
	}
	found(len(parts) == 1)
	switch name {
	case "graph":
		only(q, scopeParams+" session_id include_observations limit")
		return v.graph(q.Get("session_id"), boolParam(q, "include_observations", true), intParam(q, "limit", 5000, 1, 20000))
	case "sources":
		only(q, scopeParams+" limit")
		return plus(v.sources(intParam(q, "limit", 25, 1, 200)), Object{"object": "sources", "scope": v.scopeInfo(), "mode": v.api.mode, "read_only": true})
	case "memory":
		only(q, scopeParams)
		return Object{"object": "memory", "counts": fields(v.counts("", v.mock, v.synth), "notes retrieval_log"), "evidence_balance": v.group("observations", "trust"), "skills": v.api.about("skills"), "self_model": v.api.about("self-model"), "recent_episodes": serializeMany("episodes", v.recent("episodes", "1", 8)), "recent_notes": serializeMany("notes", v.recent("notes", "1", 8)), "scope": v.scopeInfo()}
	case "sync":
		only(q, "")
		return plus(v.sync, Object{"object": "sync"})
	case "health", "current", "status", "metrics":
		only(q, scopeParams)
		return v.summary(name)
	}
	reject(404, "not_found", "unknown resource")
	return nil
}
func (v *requestView) collection(table string, q url.Values) Object {
	resource := table
	threads := table == "threads"
	if threads {
		table = "questions"
	}
	allowed := str(filters[table]) + " limit offset since until order"
	if table != "sessions" {
		allowed += " include_mock include_synthetic"
	}
	if threads {
		allowed += " roots_only include_children raw"
	}
	only(q, allowed)
	limit := intParam(q, "limit", v.api.defaultSize, 1, v.api.maxSize)
	offset := intParam(q, "offset", 0, 0, 1e9)
	order := strings.ToLower(first(q.Get("order"), "desc"))
	bad(contains(order, "asc desc"), "invalid order")
	col := "created_at"
	conditions := []string{v.scope(table)}
	args := []any{}
	if table == "sessions" {
		conditions = []string{"1"}
		col = "started_at"
	}
	if threads && boolParam(q, "roots_only", !boolParam(q, "include_children", false)) {
		conditions = append(conditions, "parent_id IS NULL")
	}
	for k := range q {
		val := q.Get(k)
		switch k {
		case "pretty", "limit", "offset", "order", "raw", "include_mock", "include_synthetic", "roots_only", "include_children":
			continue
		case "since", "until":
			op := ">="
			if k == "until" {
				op = "<="
			}
			if len(val) == 10 {
				val += "T00:00:00Z"
			}
			ts, err := time.Parse(time.RFC3339Nano, val)
			bad(err == nil, "invalid timestamp")
			conditions = append(conditions, "julianday("+col+")"+op+"julianday(?)")
			args = append(args, ts.UTC().Format(time.RFC3339Nano))
		case "q":
			words := terms.FindAllString(val, 16)
			bad(len(words) > 0, "no searchable terms")
			fts := table + "_fts"
			conditions = append(conditions, "id IN (SELECT "+strings.Fields(indexFields[table])[0]+" FROM "+fts+" WHERE "+fts+" MATCH ?)")
			args = append(args, "\""+strings.Join(words, "\" OR \"")+"\"")
		case "domain":
			domain := strings.TrimPrefix(strings.ToLower(val), "www.")
			if u, e := url.Parse(val); e == nil && u.Hostname() != "" {
				domain = strings.TrimPrefix(strings.ToLower(u.Hostname()), "www.")
			}
			bad(domain != "" && !strings.ContainsAny(domain, "%_/"), "domain required")
			checks := []string{}
			for _, field := range []string{"source", "requested_url", "final_url"} {
				for _, prefix := range []string{"://", "://www."} {
					checks = append(checks, "lower("+field+"||'/') LIKE ?")
					args = append(args, "%"+prefix+domain+"/%")
				}
			}
			conditions = append(conditions, "("+strings.Join(checks, " OR ")+")")
		case "tag":
			conditions = append(conditions, "instr(tags,?)>0")
			args = append(args, val)
		case "provenance":
			bad(contains(val, "real mock calibration unknown"), "invalid provenance")
			cond := "(" + provenance + ")=?"
			if table != "sessions" {
				cond = "session_id IN (SELECT id FROM sessions WHERE " + cond + ")"
				if val == "real" {
					cond = "(session_id IS NULL OR " + cond + ")"
				}
			}
			conditions = append(conditions, cond)
			args = append(args, val)
		default:
			var arg any = val
			if contains(k, "resolved is_heldout heldout used helped chosen") {
				arg = boolParam(q, k, false)
				if k == "heldout" {
					k = "is_heldout"
				}
			}
			if contains(k, "seed pid n exit_code") {
				arg = intParam(q, k, 0, -1<<60, 1<<60)
			}
			conditions = append(conditions, k+"=?")
			args = append(args, arg)
		}
	}
	clause := " FROM " + table + " WHERE " + strings.Join(conditions, " AND ")
	total := integer(v.scalar("SELECT count(*)"+clause, args...))
	rows := v.all("SELECT *"+clause+" ORDER BY "+col+" "+order+",id "+order+" LIMIT ? OFFSET ?", append(args, limit, offset)...)
	items := []Object{}
	for _, row := range rows {
		if threads {
			items = append(items, v.thread(str(row["id"])))
		} else {
			items = append(items, v.item(table, row, false))
		}
	}
	return Object{"object": "list", "resource": resource, "items": items, "scope": v.scopeInfo(), "pagination": Object{"limit": limit, "offset": offset, "total": total, "returned": len(items), "has_more": offset+len(items) < total, "order": order}}
}
func (v *requestView) thread(k string) Object {
	q := v.item("questions", v.get("questions", k), true)
	found(q != nil)
	out := Object{"object": "thread", "question": q, "events": q["status_history"], "conclusions": q["conclusions"], "latest_conclusion": q["latest_conclusion"]}
	for _, table := range []string{"questions", "theories", "predictions", "experiments", "revisions"} {
		field, cond := table, "question_id=?"
		if table == "questions" {
			field, cond = "children", "parent_id=?"
		}
		if table == "revisions" {
			cond = "theory_id IN (SELECT id FROM theories WHERE question_id=?)"
		}
		rows := v.all("SELECT * FROM "+table+" WHERE "+cond+" AND "+v.scope(table)+" ORDER BY created_at LIMIT 200", k)
		items := []Object{}
		for _, r := range rows {
			items = append(items, v.item(table, r, true))
		}
		out[field] = items
	}
	ancestors := []Object{}
	parent := str(q["parent_id"])
	seen := map[string]bool{k: true}
	for parent != "" && !seen[parent] && len(ancestors) < 50 {
		seen[parent] = true
		r := v.one("SELECT * FROM questions WHERE id=? AND "+v.scope("questions"), parent)
		if r == nil {
			break
		}
		ancestors = append(ancestors, serialize("questions", r))
		parent = str(r["parent_id"])
	}
	out["ancestors"] = ancestors
	obs := []Object{}
	missing := []string{}
	for _, oid := range stringsOf(obj(q["origin"])["observation_ids"]) {
		r := v.get("observations", oid)
		if r != nil {
			obs = append(obs, v.item("observations", r, true))
		} else {
			missing = append(missing, oid)
		}
	}
	out["origin_observations"] = obs
	out["missing_origin_observation_ids"] = missing
	counts := Object{}
	for key, val := range out {
		if items, ok := val.([]Object); ok {
			counts[key] = len(items)
		}
	}
	out["counts"] = counts
	return out
}
func (v *requestView) graph(sid string, obs bool, limit int) Object {
	nodes, edges := []Object{}, []Object{}
	byType := Object{}
	truncated := false
	items := map[string]Object{}
	for _, table := range strings.Fields("sessions questions theories predictions revisions experiments experiment_runs surprises episodes artifacts notes actions observations") {
		if !obs && table == "observations" {
			continue
		}
		cond := v.scope(table)
		if sid != "" {
			cond = "1"
		}
		args := []any{}
		if sid != "" {
			key := "session_id"
			if table == "sessions" {
				key = "id"
			}
			if table == "experiment_runs" {
				key = "(SELECT session_id FROM experiments WHERE id=experiment_id)"
			}
			cond += " AND " + key + "=?"
			args = append(args, sid)
		}
		for _, r := range v.all("SELECT * FROM "+table+" WHERE "+cond+" ORDER BY rowid DESC LIMIT ?", append(args, limit-len(nodes)+1)...) {
			if len(nodes) >= limit {
				truncated = true
				break
			}
			item := serialize(table, r)
			k := str(item["id"])
			items[k] = item
			typ := singular(table)
			add(byType, typ, 1)
			if table == "sessions" {
				item["session_id"] = k
			}
			if table == "experiment_runs" {
				item["session_id"] = items[str(item["experiment_id"])]["session_id"]
			}
			label := first(str(item["title"]), str(item["text"]), str(item["statement"]), str(item["name"]), str(item["content"]), str(item["summary"]), k)
			if typ != "session" {
				item["provenance"] = items[str(item["session_id"])]["provenance"]
			}
			nodes = append(nodes, plus(fields(item, "id created_at session_id status provenance"), Object{"type": typ, "label": clip(label, 160), "href": "/v1/" + strings.ReplaceAll(table, "_", "-") + "/" + k}))
		}
	}
	seen := map[[3]string]bool{}
	edge := func(a, b any, typ string) {
		x, y := str(a), str(b)
		key := [3]string{x, y, typ}
		if x != y && items[x] != nil && items[y] != nil && !seen[key] {
			edges = append(edges, Object{"source": x, "target": y, "type": typ})
			seen[key] = true
		}
	}
	for _, node := range nodes {
		k := str(node["id"])
		r := items[k]
		typ := str(node["type"])
		edge(r["session_id"], k, "session_contains")
		for _, parent := range []string{"theory", "question", "prediction"} {
			edge(r[parent+"_id"], k, parent+"_has_"+typ)
		}
		edge(r["supersedes"], k, "theory_supersedes")
		edge(r["parent_id"], k, "question_parent")
		edge(r["experiment_id"], k, "experiment_has_run")
		edge(obj(r["manifest"])["experiment_id"], k, "experiment_has_artifact")
		for _, a := range list(obj(r["result"])["artifacts"]) {
			edge(k, obj(a)["artifact_id"], "experiment_has_artifact")
		}
		for _, a := range list(r["artifacts"]) {
			edge(k, a, "episode_references_artifact")
		}
		for _, o := range list(obj(r["origin"])["observation_ids"]) {
			edge(k, o, "question_cites_observation")
		}
		for _, o := range list(r["observation_ids"]) {
			edge(k, o, "note_cites_observation")
		}
		for _, p := range list(r["prediction_error_ids"]) {
			edge(k, p, "revision_cites_prediction")
		}
	}
	return Object{"object": "graph", "session_id": sid, "scope": v.scopeInfo(), "include_observations": obs, "truncated": truncated, "counts": Object{"nodes": len(nodes), "edges": len(edges), "by_type": byType}, "nodes": nodes, "edges": edges}
}
func (v *requestView) summary(name string) Object {
	h := v.api
	live := h.mode == "live"
	out := Object{"object": name, "mode": h.mode, "scope": v.scopeInfo(), "generated_at": now()}
	var doc Object
	_ = attempt(func() { doc = obj(public(readObject(v.statusPath))) })
	source, kind := "state/status.json", "live_export"
	if !live {
		source = "generations/" + str(v.sync["generation_id"]) + "/status/status.json"
		kind = "replica_snapshot"
		out["sync"] = v.sync
	}
	available := len(doc) > 0
	ageSec := age(doc["generated_at"])
	stale := available && ageSec > float64(h.stale)
	export := Object{"available": available, "source": source, "age_seconds": ageSec, "generated_at": doc["generated_at"], "stale": stale, "stale_after_seconds": h.stale}
	if !available {
		export["reason"] = "no readable status export"
		export["source"] = nil
		export["age_seconds"] = nil
		doc = nil
	}
	out["freshness"] = plus(export, Object{"kind": kind, "generation_id": v.sync["generation_id"], "received_at": v.sync["received_at"]})
	out["agent_activity"] = Object{"determinable": live, "session_current": live}
	session := serialize("sessions", v.one("SELECT * FROM sessions WHERE "+v.scope("sessions")+" ORDER BY started_at DESC LIMIT 1"))
	if session != nil && !live {
		session["current"] = false
	}
	state := first(str(doc["state"]), str(session["status"]), "unknown")
	switch name {
	case "status":
		out = plus(out, export)
		out["status"] = doc
		if !available {
			derived := v.status(session, "")
			episode := serialize("episodes", v.latest("episodes"))
			if episode != nil {
				for i, x := range list(episode["artifacts"]) {
					if filepath.IsAbs(str(x)) {
						list(episode["artifacts"])[i] = filepath.Base(str(x))
					}
				}
			}
			derived["last_episode"] = episode
			derived["last_artifact"] = serialize("artifacts", v.latest("artifacts"))
			out["derived"] = public(decode(encode(derived)))
		}
		out["operational"] = Object{"pause_requested": live && exists(h.state("PAUSE")), "stop_requested": live && exists(h.state("STOP"))}
		return out
	case "health":
		g := Object{"state": state, "session": plus(fields(session, "id status mode"), Object{"current": live}), "reachability": "local", "status_export": export}
		if !live {
			g["reachability"] = "unknown"
			g["last_reported_state"] = state
			g["last_reported_at"] = doc["generated_at"]
			if stale || yes(v.sync["stale"]) {
				g["state"] = "unknown"
			}
		}
		newer := integer(v.scalar("PRAGMA user_version")) > 2
		health := "ok"
		if newer {
			health = "degraded"
		}
		return plus(out, Object{"status": health, "release": "0.1.0", "uptime_seconds": time.Since(h.started).Seconds(), "database": Object{"available": true, "schema_newer_than_api": newer, "schema_version": v.scalar("PRAGMA user_version"), "read_only": true}, "api": Object{"started_at": h.started, "read_only": true, "auth_required": h.token != ""}, "gochujang": g, "checks": Object{"database": true}, "warnings": []string{}})
	}
	counts, raw := v.counts("", v.mock, v.synth), v.counts("", true, true)
	excluded := exclusions(raw, counts)
	excluded["mock_sessions"] = 0
	excluded["synthetic_sessions"] = 0
	if !v.mock {
		excluded["mock_sessions"] = v.scalar("SELECT count(*) FROM sessions WHERE " + mockSQL)
	}
	if !v.synth {
		excluded["synthetic_sessions"] = v.scalar("SELECT count(*) FROM sessions WHERE mode='synthetic'")
	}
	counts["excluded"] = excluded
	counts["filters"] = v.scopeInfo()
	counts["worlds"] = v.group("observations", "world")
	evidence := v.group("observations", "trust")
	if name == "metrics" {
		usage := Object{"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "model_calls": 0}
		calls, last := Object{}, Object{}
		for _, step := range v.all("SELECT * FROM steps WHERE " + v.scope("steps")) {
			latest := step["session_id"] == session["id"]
			if step["phase"] == "action" {
				add(calls, str(step["kind"]), 1)
				if latest {
					add(last, str(step["kind"]), 1)
				}
			} else if latest && step["phase"] == "model" {
				add(usage, "model_calls", 1)
				for key, n := range obj(obj(decode(str(step["detail_json"])))["usage"]) {
					add(usage, key, integer(n))
				}
			}
		}
		g := Object{"state": state, "status_export": export, "latest_session": session, "sessions_by_provenance": (view{v.store, true, true}).group("sessions", provenance), "sessions_by_status": (view{v.store, true, true}).group("sessions", "status"), "latest_session_usage": usage, "tool_calls": calls, "latest_session_tool_calls": last, "budgets": doc["budgets"], "experiments": v.one("SELECT count(*) runs, coalesce(sum(wall_time),0) wall_time_seconds, coalesce(sum(exit_code=0),0) successful_exit_runs FROM experiment_runs WHERE " + v.scope("experiment_runs")), "evidence_balance": evidence}
		return plus(out, Object{"api": Object{"started_at": h.started, "uptime_seconds": time.Since(h.started).Seconds()}, "database": Object{"counts": counts, "raw_counts": raw, "schema_version": v.scalar("PRAGMA user_version"), "counts_scope": v.scopeInfo()}, "gochujang": g, "model": doc["model"], "resources": Object{}})
	}
	questions := serializeMany("questions", v.recent("questions", "status='open'", 8))
	var active Object
	if len(questions) > 0 {
		active = questions[0]
	}
	out = plus(out, Object{"status_export": export, "status": doc, "session": session, "counts": counts, "raw_counts": raw, "evidence_balance": evidence, "open_questions": questions, "active_question": active, "unresolved_predictions": serializeMany("predictions", v.recent("predictions", "resolved=0", 8)), "recent_activity": serializeMany("steps", v.recent("steps", "1", 15))})
	for field, table := range map[string]string{"latest_episode": "episodes", "last_artifact": "artifacts", "last_surprise": "surprises", "latest_theory": "theories", "latest_experiment": "experiments"} {
		out[field] = v.item(table, v.latest(table), true)
	}
	return obj(public(decode(encode(out))))
}
