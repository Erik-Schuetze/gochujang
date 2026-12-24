package main

import (
	"context"
	"fmt"
	"net/http"
	"net/url"
	"os"
	"slices"
	"strings"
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
	excluded := exclusions(v.counts("", true, true), counts)
	counts["excluded"] = excluded
	counts["worlds"] = v.group("observations", "world")
	last := v.latest("steps")
	return Object{"state": first(state, str(session["status"]), "idle"), "generated_at": now(), "session": fields(session, "id status mode started_at last_step"), "last_action": plus(fields(last, "phase kind status"), Object{"at": last["created_at"]}), "counts": counts, "open_questions": v.recent("questions", "status='open'", 8), "last_artifact": v.latest("artifacts"), "last_surprise": v.latest("surprises"), "unresolved_predictions": v.recent("predictions", "resolved=0", 5), "evidence_balance": v.group("observations", "trust"), "counts_scope": Object{"excluded": excluded, "include_mock": v.mock, "include_synthetic": v.synth}, "research_scope": Object{"include_mock": v.mock, "include_synthetic": v.synth, "excluded": excluded, "worlds": counts["worlds"], "sources": v.sources(25)}}
}
func (s *session) export(state string) {
	v := view{s.store, false, false}
	doc := v.status(s.get("sessions", s.sid), state)
	doc["budgets"] = Object{"model_calls": s.turns, "tool_calls": s.toolCalls, "completion_tokens": s.completion, "prompt_tokens": s.prompt, "steps": s.steps}
	doc["model"] = fields(readObject(s.state("server/server.json")), "owned pid port provenance")
	save(s.state("status.json"), doc)
	atomic(s.state("status.md"), []byte(fmt.Sprintf("# Gochu\n\n%s · %s\n\n%s\n", s.sid, state, encode(doc["budgets"]))))
}
func (a *app) journal(key string, write bool) string {
	if key == "" {
		key = str(a.scalar("SELECT id FROM sessions ORDER BY rowid DESC LIMIT 1"))
	}
	var buf strings.Builder
	fmt.Fprintf(&buf, "# Gochu journal — %s\n\n", key)
	for _, r := range a.all("SELECT * FROM steps WHERE session_id=? AND phase='model' ORDER BY n LIMIT 400", key) {
		d := obj(decode(str(r["detail_json"])))
		fmt.Fprintf(&buf, "## Step %v\n\n%s\n\n%s\n\n", r["n"], str(d["content"]), str(d["reasoning_excerpt"]))
	}
	if write {
		atomic(a.state("journal.md"), []byte(buf.String()))
	}
	return buf.String()
}
func (a *app) doctor(network, sandbox bool) Object {
	checks := []Object{}
	ok := true
	test := func(name string, fn func()) {
		r := Object{"name": name, "ok": true}
		if e := attempt(fn); e != nil {
			ok = false
			r["ok"] = false
			r["error"] = e.Error()
		}
		checks = append(checks, r)
	}
	test("sqlite", func() {
		require(a.scalar("PRAGMA integrity_check") == "ok", "database integrity failure")
		require(len(a.all("PRAGMA foreign_key_check")) == 0, "broken links")
	})
	test("model", func() { a.serverArgs() })
	test("workspace", func() {
		inspect(a.path("lab"))
		require(must(os.Stat(a.state(""))).Mode().Perm() == 0700, "insecure state")
	})
	if network {
		test("search", func() { checkSearch(a) })
	}
	if sandbox {
		test("sandbox", func() { checkSandbox(a) })
	}
	return Object{"ok": ok, "checks": checks, "generated_at": now()}
}
func checkSearch(a *app) {
	client := http.Client{Timeout: 4 * time.Second, CheckRedirect: noRedirect}
	r := must(client.Get(str(a.section("web")["searxng"])))
	defer r.Body.Close()
	require(r.StatusCode == 200, "search service unavailable")
}
func checkSandbox(a *app) {
	lab := must(os.MkdirTemp(a.state(""), "canary-"))
	defer os.RemoveAll(lab)
	r := a.sandbox(context.Background(), lab, []string{"/bin/sh", "-c", "test ! -e /dev/kfd && test ! -e /dev/dri && test ! -e /state && test ! -e /etc/passwd"}, 8, false, nil, 0, 0)
	require(integer(r["exit_code"]) == 0, "sandbox canary failed: %s", r["stderr"])
}
