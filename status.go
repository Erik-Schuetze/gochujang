package main

import (
	"bytes"
	"context"
	"fmt"
	"net/url"
	"os"
	"os/exec"
	"slices"
	"strings"
	"syscall"
	"time"
)

type view struct {
	*store
	mock, synth bool
}

func (v view) scope(table string) string { return scopeSQL(table, v.mock, v.synth) }
func (v view) recent(table, filter string, n int) []Object {
	return v.all("SELECT * FROM "+table+" WHERE "+v.scope(table)+" AND "+filter+" ORDER BY rowid DESC LIMIT ?", n)
}
func (v view) latest(table string) Object {
	rows := v.recent(table, "1", 1)
	if len(rows) == 0 {
		return nil
	}
	return rows[0]
}
func (v view) group(table, key string) Object {
	result := Object{}
	for _, r := range v.all("SELECT " + key + " label,count(*) n FROM " + table + " WHERE " + v.scope(table) + " GROUP BY label") {
		result[str(r["label"])] = r["n"]
	}
	return result
}
func (v view) sources(limit int) Object {
	domains, engines, sources := Object{}, Object{}, Object{}
	total, hits, pdfs := 0, 0, 0
	for _, r := range v.all("SELECT final_url,requested_url,source,provenance_json,content_type FROM observations WHERE " + v.scope("observations")) {
		total++
		u, e := url.Parse(first(str(r["final_url"]), str(r["requested_url"]), str(r["source"])))
		if e == nil && u.Hostname() != "" {
			add(domains, strings.TrimPrefix(strings.ToLower(u.Hostname()), "www."), 1)
		}
		prov := obj(decode(str(r["provenance_json"])))
		if yes(prov["cache_hit"]) {
			hits++
		}
		if r["content_type"] == "application/pdf" || yes(prov["pdf"]) {
			pdfs++
		}
		if engine := str(prov["engine"]); engine != "" {
			add(engines, engine, 1)
		}
		if src := str(r["source"]); src != "" {
			add(sources, src, 1)
		}
	}
	rank := func(k string, m Object) []Object {
		rows := []Object{}
		for label, n := range m {
			rows = append(rows, Object{k: label, "count": n})
		}
		slices.SortFunc(rows, func(a, b Object) int {
			if a["count"] != b["count"] {
				return integer(b["count"]) - integer(a["count"])
			}
			return strings.Compare(str(a[k]), str(b[k]))
		})
		return rows[:min(limit, len(rows))]
	}
	return Object{"observation_count": total, "by_world": v.group("observations", "world"), "by_trust": v.group("observations", "trust"), "by_action": v.group("observations", "action"), "domains": rank("domain", domains), "engines": rank("engine", engines), "sources": rank("source", sources), "cache_hits": hits, "pdf_documents": pdfs, "filters": Object{"include_mock": v.mock, "include_synthetic": v.synth}}
}
func exclusions(raw, research Object) Object {
	out := Object{}
	for key, total := range raw {
		out[key] = integer(total) - integer(research[key])
	}
	return out
}
func (v view) status(session Object, state string) Object {
	if session == nil {
		session = v.latest("sessions")
	}
	counts := v.counts("", v.mock, v.synth)
	// Preserve the historical breakdown. A mock synthetic session is
	// present in both categories, so raw minus filtered is insufficient.
	excluded := v.one(`SELECT
		(SELECT count(*) FROM sessions WHERE ` + mockSQL + `) AS mock_sessions,
		(SELECT count(*) FROM observations WHERE session_id IN (SELECT id FROM sessions WHERE ` + mockSQL + `)) AS mock_observations,
		(SELECT count(*) FROM sessions WHERE mode='synthetic') AS synthetic_sessions,
		(SELECT count(*) FROM observations WHERE session_id IN (SELECT id FROM sessions WHERE mode='synthetic')) AS synthetic_session_observations,
		(SELECT count(*) FROM observations WHERE world='synthetic') AS synthetic_observations`)
	counts["excluded"] = excluded
	counts["filters"] = Object{"include_mock": v.mock, "include_synthetic": v.synth, "raw": false}
	counts["unresolved_predictions"] = v.scalar("SELECT count(*) FROM predictions WHERE resolved=0 AND " + v.scope("predictions"))
	counts["db_bytes"] = 0
	if file, err := os.Stat(str(v.scalar("SELECT file FROM pragma_database_list WHERE name='main'"))); err == nil {
		counts["db_bytes"] = file.Size()
	}
	counts["worlds"] = v.group("observations", "world")
	last := v.latest("steps")
	return Object{"state": first(state, str(session["status"]), "idle"), "generated_at": now(), "session": fields(session, "id status mode started_at last_step"), "last_action": plus(fields(last, "phase kind status"), Object{"at": last["created_at"]}), "counts": counts, "open_questions": v.recent("questions", "status='open'", 8), "last_artifact": v.latest("artifacts"), "last_surprise": v.latest("surprises"), "unresolved_predictions": v.recent("predictions", "resolved=0", 5), "evidence_balance": v.group("observations", "trust"), "counts_scope": Object{"excluded": excluded, "include_mock": v.mock, "include_synthetic": v.synth}, "research_scope": Object{"include_mock": v.mock, "include_synthetic": v.synth, "excluded": excluded, "excluded_worlds": []string{"synthetic"}, "worlds": counts["worlds"], "sources": v.sources(25)}}
}
func (a *app) serverRecord() Object {
	var rec Object
	_ = attempt(func() { rec = readObject(a.state("server/server.json")) })
	return rec
}
func (a *app) modelStatus() Object {
	m := a.serverRecord()
	return Object{"owned": yes(m["owned"]), "pid": m["pid"], "port": m["port"], "provenance": m["provenance"]}
}
func (s *session) budgetView() Object {
	b, w := s.section("budgets"), s.section("web")
	out := Object{"wall_hard_s": b["session_wall_hard_s"], "web": Object{"calls": s.net.calls, "downloads": s.net.downloads, "downloads_hard": w["max_downloads_per_session"], "bytes": s.net.bytes, "bytes_hard": w["max_download_bytes_per_session"]}}
	for k, n := range map[string]int{"model_calls": s.turns, "tool_calls": s.toolCalls, "completion_tokens": s.completion, "text_only_turns": s.textOnly} {
		item := Object{"used": n, "hard": b[k+"_hard"]}
		if val := b[k+"_soft"]; val != nil {
			item["soft"] = val
		}
		out[k] = item
	}
	return out
}
func (s *session) export(state string) {
	v := view{s.store, false, s.synthetic()}
	doc := v.status(s.get("sessions", s.sid), state)
	doc["budgets"] = s.budgetView()
	doc["model"] = s.modelStatus()
	doc["last_tool"] = s.lastTool
	if s.lastTool == nil {
		doc["last_tool"] = Object{"name": "session start"}
	}
	save(s.state("status.json"), doc)
	atomic(s.state("status.md"), []byte(statusMarkdown(doc)))
	s.journal(s.sid, true)
}
func statusMarkdown(doc Object) string {
	var b strings.Builder
	sess, act, m := obj(doc["session"]), obj(doc["last_action"]), obj(doc["model"])
	fmt.Fprintf(&b, "# Gochu status — %s\n\nGenerated: %v\n\n- Session: `%v` (%v, mode %v)\n- Last action: %v [%v]\n- Model: owned=%v port=%v\n- Evidence balance: %s\n- Counts: %s\n", doc["state"], doc["generated_at"], sess["id"], sess["status"], sess["mode"], act["kind"], act["status"], m["owned"], m["port"], encode(doc["evidence_balance"]), encode(doc["counts"]))
	for _, k := range []string{"open_questions", "unresolved_predictions"} {
		fmt.Fprintf(&b, "\n## %s\n", map[string]string{"open_questions": "Open questions", "unresolved_predictions": "Unresolved predictions"}[k])
		rows, _ := doc[k].([]Object)
		if len(rows) == 0 {
			fmt.Fprintln(&b, "- (none)")
		}
		for _, row := range rows {
			if k == "open_questions" {
				fmt.Fprintf(&b, "- `%v` [%v] %v\n", row["id"], row["kind"], row["text"])
			} else {
				fmt.Fprintf(&b, "- `%v` theory `%v`: %v\n", row["id"], row["theory_id"], row["expected_json"])
			}
		}
	}
	if r := obj(doc["last_surprise"]); r != nil {
		fmt.Fprintf(&b, "\n## Last surprise\n- `%v` classification=%v error=%v\n", r["id"], r["classification"], r["error_value"])
	}
	if r := obj(doc["last_artifact"]); r != nil {
		fmt.Fprintf(&b, "\n## Last artifact\n- `%v` /%s (%v bytes)\n", r["id"], strings.TrimPrefix(str(r["path"]), "lab/"), r["size"])
	}
	return b.String()
}

func (s *session) feed(message string) {
	const maxFeed = 8 << 20
	p := s.state("feed.md")
	line := []byte(fmt.Sprintf("- %s `%s` %s\n", now(), s.sid, strings.ReplaceAll(clip(message, 4096), "\n", " ")))
	var history []byte
	if exists(p) {
		f := must(os.OpenFile(p, os.O_RDONLY|syscall.O_NOFOLLOW|syscall.O_NONBLOCK, 0))
		defer f.Close()
		start := max(0, regular(f).Size()+int64(len(line))-maxFeed)
		must(f.Seek(start, 0))
		history = readLimit(f, maxFeed)
		if start > 0 {
			_, history, _ = bytes.Cut(history, []byte("\n"))
		}
	}
	atomic(p, append(history, line...))
}
func (a *app) journal(key string, write bool) string {
	if key == "" {
		key = str(a.scalar("SELECT id FROM sessions ORDER BY started_at DESC LIMIT 1"))
	}
	if key == "" {
		return "# Gochu journal\n\nNo sessions yet.\n"
	}
	var b strings.Builder
	fmt.Fprintf(&b, "# Gochu journal — `%s`\n\nSession status: `%s`\n\n", key, first(str(a.get("sessions", key)["status"]), "unknown"))
	for _, r := range a.all("SELECT * FROM steps WHERE session_id=? ORDER BY n LIMIT 400", key) {
		d := obj(decode(str(r["detail_json"])))
		if r["phase"] != "model" {
			fmt.Fprintf(&b, "- step %v `%v`: %s\n", r["n"], r["kind"], clip(str(d["args"]), 700))
			if v := str(d["result"]); v != "" {
				fmt.Fprintf(&b, "  Result: %s\n", clip(v, 700))
			}
			continue
		}
		fmt.Fprintf(&b, "\n## step %v — model turn (%v)\n", r["n"], r["created_at"])
		if v := first(str(d["content"]), str(d["error"])); v != "" {
			fmt.Fprintln(&b, clip(v, 8000))
		}
		if v := str(d["reasoning_excerpt"]); v != "" {
			fmt.Fprintf(&b, "\nReasoning excerpt (truncated):\n> %s\n", strings.ReplaceAll(clip(v, 2000), "\n", "\n> "))
		}
		if calls := stringsOf(d["tool_calls"]); len(calls) > 0 {
			fmt.Fprintln(&b, "Tool calls: "+strings.Join(calls, ", "))
		}
	}
	if write {
		atomic(a.state("journal.md"), []byte(b.String()))
	}
	return b.String()
}
func (a *app) doctor(network, sandbox bool) Object {
	checks := []Object{}
	ok := true
	add := func(name string, required, passed bool, detail any) {
		if required && !passed {
			ok = false
		}
		checks = append(checks, Object{"name": name, "required": required, "ok": passed, "detail": detail})
	}
	test := func(name string, required bool, fn func() any) {
		var detail any
		err := attempt(func() { detail = fn() })
		if err != nil {
			detail = err.Error()
		}
		add(name, required, err == nil, detail)
	}
	add("root", true, exists(a.root), a.root)
	add("config", false, exists(a.path("config/gochujang.toml")), a.path("config/gochujang.toml"))
	test("directories", true, func() any { inspect(a.path("lab")); return Object{"missing": []string{}} })
	test("db", true, func() any {
		require(a.scalar("PRAGMA integrity_check") == "ok", "database integrity failure")
		require(len(a.all("PRAGMA foreign_key_check")) == 0, "broken links")
		return Object{"version": a.scalar("PRAGMA user_version"), "integrity": "ok", "path": a.state("gochujang.db")}
	})
	mode := must(os.Stat(a.state(""))).Mode().Perm()
	add("state_perms", true, mode == 0700, fmt.Sprintf("0o%o", mode))
	cfg := a.section("server")
	attached := yes(cfg["attach"])
	test("model", !attached, func() any { argv := a.serverArgs(); return a.provenance(argv)["model_shards"] })
	test("llama_server", !attached, func() any { return Object{"path": must(exec.LookPath(expand(str(cfg["binary"]))))} })
	for _, k := range []string{"template", "mmproj", "draft_model"} {
		path := expand(str(cfg[k]))
		required := path != "" && (k != "draft_model" || yes(cfg["speculative"])) && !attached
		add(k, required, path == "" || fingerprint(path) != nil, first(path, "not configured"))
	}
	test("python_deps", true, func() any {
		ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
		defer cancel()
		cmd := exec.CommandContext(ctx, str(a.section("sandbox")["python"]), "-I", "-B", "-c", "import json,importlib.metadata as m; print(json.dumps({d.name.lower():d.version for d in m.distributions() if d.name.lower() in ('numpy','matplotlib')}))")
		deps := obj(decode(string(must(cmd.Output()))))
		require(deps["numpy"] != nil, "numpy unavailable in sandbox interpreter")
		return deps
	})
	if sandbox {
		test("sandbox_canary", true, func() any { checkSandbox(a); return Object{"ok": true, "cgroup_available": scopeAvailable()} })
	} else {
		_, e := exec.LookPath("bwrap")
		add("sandbox_canary", false, e == nil, "not exercised")
	}
	test("disk", true, func() any {
		var stat syscall.Statfs_t
		check(syscall.Statfs(a.root, &stat))
		free := float64(stat.Bavail) * float64(stat.Bsize) / (1 << 30)
		require(free > 5, "only %.1f GiB free", free)
		return Object{"free_gib": round(free, 10)}
	})
	free := gpuFree()
	add("gpu_vram", false, free >= 0, Object{"free_mib": free})
	healthy := a.healthy()
	add("model_port", attached, !attached || healthy, Object{"port": cfg["port"], "owned_running": a.owned(a.serverRecord()), "healthy": healthy})
	if network {
		test("web_search", false, func() any {
			ctx, cancel := context.WithTimeout(context.Background(), 8*time.Second)
			defer cancel()
			s := session{app: a, ctx: ctx}
			_, sources := s.external(Object{}, "web", "search", Object{"q": "gochujang connectivity check"})
			return Object{"searxng": a.section("web")["searxng"], "results": len(sources)}
		})
	} else {
		add("web_search", false, false, "not exercised")
	}
	return Object{"ok": ok, "checks": checks, "checked_at": now(), "root": a.root}
}
func checkSandbox(a *app) {
	lab := must(os.MkdirTemp(a.state(""), "canary-"))
	defer os.RemoveAll(lab)
	r := a.sandbox(context.Background(), lab, []string{"/bin/sh", "-c", "test ! -e /dev/kfd && test ! -e /dev/dri && test ! -e /state && test ! -e /etc/passwd"}, 8, false, nil, 0, 0)
	require(integer(r["exit_code"]) == 0, "sandbox canary failed: %s", r["stderr"])
}
