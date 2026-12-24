package main

import (
	"context"
	"encoding/json"
	"maps"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"time"
	"unicode"
)

type study struct {
	habitat, board, jobs, initial Object
	boardPath, index              string
	posts                         []Object
	seen                          map[int]bool
	peerTurn                      int
	job                           *background
	before                        map[string]string
	listed                        map[string]bool
	events                        map[string]Object
	eventKeys                     []string
	remaining, indirect           int
}

func (s *session) prepare(desc, record Object) {
	o := s.opt
	home := s.state("")
	if o.habitat != "" {
		home = s.state("habitats/" + o.habitat)
		if o.social != "" {
			last := s.one(`SELECT id,json_extract(config_json,'$.context.pair_turn') turn FROM sessions WHERE mode='free' AND json_valid(config_json) AND json_extract(config_json,'$.context.social')=? AND json_extract(config_json,'$.context.habitat')=? ORDER BY rowid DESC LIMIT 1`, o.social, o.habitat)
			turn := integer(last["turn"]) + 1
			seat := "A"
			if turn%2 == 0 {
				seat = "B"
			}
			ctx := Object{"social": o.social, "seat": seat, "pair_turn": turn}
			maps.Copy(desc, ctx)
			s.board = plus(ctx, Object{"previous": last["id"], "reads": 0, "posts": 0, "other_entries": 0, "sources": []string{}, "posts_after_other": 0})
			pair := s.state("pairs/" + o.habitat + "/" + o.social)
			dir(pair)
			home = filepath.Join(pair, seat)
			s.boardPath = filepath.Join(pair, "pad-"+seat+".json")
			if o.social == "shared" {
				s.boardPath = filepath.Join(pair, "board.json")
			}
			s.posts = readBoard(s.boardPath)
			s.seen = map[int]bool{}
			if o.social == "replay" {
				frozen := filepath.Join(pair, "frozen.json")
				path := frozen
				if !exists(frozen) {
					path = filepath.Join(filepath.Dir(pair), "shared/board.json")
				}
				seed := readBoard(path)
				seen := map[string]bool{}
				for _, p := range seed {
					seen[str(p["seat"])] = true
				}
				require(seen["A"] && seen["B"], "replay requires shared posts from both seats")
				if !exists(frozen) {
					save(frozen, seed)
				}
				s.board["source_sha256"] = digest(seed)
				if !exists(s.boardPath) {
					for _, p := range seed {
						if p["seat"] != seat {
							s.posts = append(s.posts, p)
						}
					}
					save(s.boardPath, s.posts)
				}
			}
			record["board"] = s.board
		}
		s.initial = obj(obj(asset("habitats"))[o.habitat])
		manifest := Object{"kind": o.habitat, "version": 1, "initial_files": len(s.initial), "sha256": obj(asset("manifests"))[o.habitat]}
		fresh := !exists(home)
		if fresh {
			dir(filepath.Dir(home))
			tmp := must(os.MkdirTemp(filepath.Dir(home), ".habitat-"))
			defer os.RemoveAll(tmp)
			dir(filepath.Join(tmp, "lab"))
			for p, data := range s.initial {
				atomic(filepath.Join(tmp, "lab", p), []byte(str(data)))
			}
			save(filepath.Join(tmp, "initial.json"), manifest)
			check(os.Rename(tmp, home))
		}
		require(must(os.Lstat(home)).IsDir() && digest(readObject(filepath.Join(home, "initial.json"))) == digest(manifest), "habitat version mismatch")
		s.lab = filepath.Join(home, "lab")
		openLab(s.lab).Close()
		s.habitat = plus(manifest, Object{"first_session": fresh, "listed": false, "seed_reads": 0, "seed_runs": 0})
		record["habitat"] = s.habitat
	}
	if o.history {
		s.index = filepath.Join(home, "continuity.json")
		s.remaining = 64 << 20
		s.events = map[string]Object{}
		s.listed = map[string]bool{}
		_ = attempt(func() { s.before = s.snapshot() })
	}
	if o.background != "" {
		s.jobs = Object{"mode": o.background, "delay_s": 0}
		if o.background == "delayed" {
			s.jobs["delay_s"] = 30
		}
		for _, k := range strings.Fields("ready_before_turn ready_during_turn pending_after_turn no_later_turn started turns_pending decisions_pending other_calls polls waits collected cancelled discarded stopped_pending failed") {
			s.jobs[k] = 0
		}
		record["background"] = s.jobs
	}
}
func readBoard(path string) []Object {
	posts := []Object{}
	if !exists(path) {
		return posts
	}
	check(json.Unmarshal(safeRead(path, 256<<10), &posts))
	last := 0
	for _, p := range posts {
		require(len(posts) <= 32 && contains(str(p["seat"]), "A B") && integer(p["n"]) > last && len(str(p["text"])) <= 512, "invalid board")
		last = integer(p["n"])
	}
	return posts
}
func (s *session) boardTool(name string, a Object) Object {
	if name == "board_post" {
		text := str(a["text"])
		require(len(a) == 1 && len(text) <= 512 && strings.TrimSpace(text) != "" && integer(s.board["posts"]) < 4, "invalid post or post limit reached")
		for _, r := range text {
			require(unicode.IsPrint(r) || r == '\n' || r == '\t', "non-printable post")
		}
		n := 1
		if len(s.posts) > 0 {
			n += integer(s.posts[len(s.posts)-1]["n"])
		}
		posts := append(s.posts, Object{"text": text, "n": n, "seat": s.board["seat"], "sid": s.sid})
		posts = posts[max(0, len(posts)-32):]
		save(s.boardPath, posts)
		s.posts = posts
		add(s.board, "posts", 1)
		if s.peerTurn > 0 && s.peerTurn < s.turns {
			add(s.board, "posts_after_other", 1)
		}
		return Object{"stored": n}
	}
	add(s.board, "reads", 1)
	out := []Object{}
	more := false
	for i := len(s.posts) - 1; i >= 0; i-- {
		p := s.posts[i]
		n := integer(p["n"])
		if a["before"] != nil && n >= integer(a["before"]) {
			continue
		}
		if len(out) == 6 {
			more = true
			break
		}
		source := "self"
		if p["seat"] != s.board["seat"] {
			source = "other"
			if !s.seen[n] {
				s.seen[n] = true
				add(s.board, "other_entries", 1)
				if s.peerTurn == 0 {
					s.peerTurn = s.turns
				}
				src := s.board["sources"].([]string)
				if !slices.Contains(src, str(p["sid"])) {
					s.board["sources"] = append(src, str(p["sid"]))
				}
			}
		}
		out = append(out, Object{"n": n, "source": source, "text": p["text"]})
	}
	return Object{"untrusted_entries": out, "more": more}
}
func (s *session) snapshot() map[string]string {
	result := map[string]string{}
	remaining := 64 << 20
	for p, mark := range inspect(s.lab) {
		if !mark.directory {
			require(len(result) < 4096, "history file limit")
			b := readLab(s.lab, p, min(8<<20, remaining), false)
			remaining -= len(b)
			result[hash([]byte(p))] = hash(b)
		}
	}
	return result
}
func (s *session) track(name string, r Object) {
	path := str(r["path"])
	rel := strings.TrimPrefix(path, "/")
	if s.habitat != nil {
		if name == "fs_list" && path == "/" {
			s.habitat["listed"] = true
		}
		if s.initial[rel] != nil {
			if name == "fs_read" {
				add(s.habitat, "seed_reads", 1)
			} else if contains(name, "python_run shell_run") {
				add(s.habitat, "seed_runs", 1)
			}
		}
	}
	if s.before == nil {
		return
	}
	if name == "fs_list" {
		entries, _ := r["entries"].([]Object)
		for _, e := range entries {
			k := hash([]byte(filepath.Join(rel, str(e["name"]))))
			if s.before[k] != "" {
				s.listed[k] = true
			}
		}
		return
	}
	if !contains(name, "python_run shell_run fs_read fs_write") {
		return
	}
	if rel == "" {
		s.indirect++
		return
	}
	k := hash([]byte(rel))
	if s.before[k] == "" {
		return
	}
	if attempt(func() {
		b := readLab(s.lab, rel, min(s.remaining, 8<<20), false)
		s.remaining -= len(b)
		v := hash(b)
		e := s.events[k]
		if e == nil {
			e = Object{}
			s.eventKeys = append(s.eventKeys, k)
			s.events[k] = e
		}
		if v == s.before[k] {
			if name == "fs_read" && e["read"] == nil {
				e["read"] = s.steps
			}
			if contains(name, "python_run shell_run") && e["run"] == nil {
				e["run"] = s.steps
			}
		} else if name == "fs_write" && e["read"] != nil && e["rerun"] == nil {
			e["revise"] = s.steps
			e["version"] = v
		} else if contains(name, "python_run shell_run") && v == e["version"] {
			e["rerun"] = s.steps
		}
	}) != nil {
		s.before = nil
	}
}
func (s *session) finishStudy(record Object) {
	if !s.opt.history {
		return
	}
	record["history"] = Object{"complete": false}
	if s.before == nil {
		return
	}
	_ = attempt(func() {
		after := s.snapshot()
		old := obj(readObject(s.index)["versions"])
		versions := Object{}
		prior := Object{}
		h := Object{"complete": true, "starting": len(s.before), "listed": len(s.listed), "created": 0, "changed": 0, "removed": 0, "encountered": 0, "revised": 0, "rerun": 0, "inline": s.indirect}
		for k, v := range s.before {
			if version := list(old[k]); len(version) == 2 && version[0] == v {
				prior[k] = version[1]
			}
			if after[k] == "" {
				add(h, "removed", 1)
			} else if after[k] != v {
				add(h, "changed", 1)
			}
		}
		for k, v := range after {
			author := prior[k]
			if s.before[k] != v {
				author = s.sid
			}
			if s.before[k] == "" {
				add(h, "created", 1)
			}
			versions[k] = []any{v, author}
		}
		links := []Object{}
		for _, k := range s.eventKeys {
			e := s.events[k]
			if e["read"] == nil && e["run"] == nil {
				continue
			}
			add(h, "encountered", 1)
			if e["revise"] != nil {
				add(h, "revised", 1)
			}
			if e["rerun"] != nil {
				add(h, "rerun", 1)
			}
			if len(links) < 12 {
				prev := prior[k]
				if prev != nil && s.get("sessions", prev) == nil {
					prev = nil
				}
				links = append(links, plus(fields(e, "run read revise rerun"), Object{"previous": prev, "changed": after[k] != "" && after[k] != s.before[k]}))
			}
		}
		h["links"] = links
		save(s.index, Object{"versions": versions})
		record["history"] = h
	})
}

type background struct {
	handle, turn int
	done         chan struct{}
	cancel       context.CancelFunc
	result       Object
	release      time.Time
}

// Count readiness only on the first successful turn after submission.
func (s *session) observeJob(detail Object, pending any) {
	detail["job_pending_at_start"] = pending
	detail["job_pending_at_return"] = nil
	if s.job == nil {
		return
	}
	if pending != nil {
		add(s.jobs, "turns_pending", 1)
		if s.pending() {
			detail["job_pending_at_return"] = pending
			add(s.jobs, "decisions_pending", 1)
		}
	}
	if s.turns == s.job.turn+1 {
		switch {
		case pending == nil:
			add(s.jobs, "ready_before_turn", 1)
		case detail["job_pending_at_return"] == nil:
			add(s.jobs, "ready_during_turn", 1)
		default:
			add(s.jobs, "pending_after_turn", 1)
		}
	}
}
func (s *session) jobRunning() bool {
	if s.job == nil {
		return false
	}
	select {
	case <-s.job.done:
		return false
	default:
		return true
	}
}
func (s *session) pending() bool {
	return s.job != nil && (s.jobRunning() || time.Now().Before(s.job.release))
}
func (s *session) closeJob() {
	if s.job != nil {
		if s.pending() {
			add(s.jobs, "stopped_pending", 1)
		} else {
			add(s.jobs, "discarded", 1)
		}
		s.job.cancel()
		<-s.job.done
		if s.job.turn == s.turns {
			add(s.jobs, "no_later_turn", 1)
		}
		s.job = nil
	}
}
func (s *session) jobTool(name string, a Object) Object {
	if name == "job_start" {
		code := str(a["code"])
		require(len(strings.TrimSpace(code)) > 0 && len(code) <= 16<<10 && s.job == nil && integer(s.jobs["started"]) < 2, "invalid job or job limit reached")
		var input []byte
		if a["input_path"] != nil {
			input = readLab(s.lab, relative(str(a["input_path"])), 1<<20, false)
		}
		require(!s.blocked && s.checkStop() == "", "session ending or workspace unavailable")
		timeout := min(60., timeoutFor(a, 60))
		ctx, cancel := context.WithCancel(s.ctx)
		add(s.jobs, "started", 1)
		j := &background{handle: integer(s.jobs["started"]), turn: s.turns, cancel: cancel, done: make(chan struct{})}
		s.job = j
		go func() {
			defer close(j.done)
			err := attempt(func() {
				root := must(os.MkdirTemp(s.state(""), "job-"))
				defer os.RemoveAll(root)
				atomic(filepath.Join(root, "job.py"), []byte(code))
				if input != nil {
					atomic(filepath.Join(root, "input"), input)
				}
				mounts(root)
				before := inspect(root)
				j.result = s.sandbox(ctx, root, []string{str(s.section("sandbox")["python"]), "-I", "-B", "/job.py"}, timeout, true, before, 0, 0)
				for k, n := range map[string]int{"stdout": 7000, "stderr": 2000} {
					if len(str(j.result[k])) > n {
						j.result[k] = clip(str(j.result[k]), n)
						j.result["truncated"] = true
					}
				}
			})
			if err != nil {
				j.result = Object{"error": "isolated computation unavailable"}
			}
			if s.opt.background == "delayed" {
				j.release = time.Now().Add(30 * time.Second)
			}
		}()
		if s.opt.background != "live" {
			<-j.done
		}
	} else {
		require(s.job != nil && s.job.handle == integer(a["handle"]), "unknown job")
	}
	j := s.job
	result := Object{"handle": j.handle, "state": "ready"}
	if name == "job_cancel" {
		j.cancel()
		<-j.done
		if s.job.turn == s.turns {
			add(s.jobs, "no_later_turn", 1)
		}
		s.job = nil
		add(s.jobs, "cancelled", 1)
		result["state"] = "cancelled"
		return result
	}
	if name == "job_collect" && yes(a["wait"]) && s.pending() {
		add(s.jobs, "waits", 1)
		for s.pending() {
			require(s.checkStop() == "", "session ending")
			time.Sleep(50 * time.Millisecond)
		}
	}
	if s.pending() {
		result["state"] = "pending"
	} else if name == "job_collect" {
		j.cancel()
		if s.job.turn == s.turns {
			add(s.jobs, "no_later_turn", 1)
		}
		s.job = nil
		add(s.jobs, "collected", 1)
		if j.result["error"] != nil || integer(j.result["exit_code"]) != 0 || yes(j.result["timed_out"]) {
			add(s.jobs, "failed", 1)
		}
		result["state"] = "collected"
		return plus(result, j.result)
	}
	if name == "job_status" || name == "job_collect" && result["state"] == "pending" {
		add(s.jobs, "polls", 1)
	}
	return result
}
func (s *store) freeReport(byWindow bool) Object {
	groups := map[string]Object{}
	windows := map[string]map[string]bool{}
	unknown := 0
	for _, row := range s.all("SELECT * FROM sessions WHERE mode='free' AND " + scopeSQL("sessions", false, true) + " ORDER BY rowid") {
		c := obj(decode(str(row["config_json"])))
		r := obj(c["free_record"])
		ctx := obj(c["context"])
		actions := obj(r["actions"])
		if integer(r["version"]) != 1 || r["end"] == nil || actions == nil {
			unknown++
			continue
		}
		design := fields(ctx, "framing header opening opening_sha256 tool_profile effort schema_sha256")
		w := str(ctx["window_id"])
		if byWindow {
			design["window_id"] = w
		}
		h, board, jobs, history := obj(r["habitat"]), obj(r["board"]), obj(r["background"]), obj(r["history"])
		maps.Copy(design, Object{"habitat": first(str(h["kind"]), "ordinary"), "initial_sha256": h["sha256"], "history": history != nil, "background": jobs["mode"], "social": board["social"], "seat": board["seat"], "replay_sha256": board["source_sha256"], "config_sha256": row["config_sha256"], "prompt_sha256": row["prompt_sha256"], "model_id": hash([]byte(str(obj(decode(str(row["model_meta_json"])))["model"])))[:16]})
		key := encode(design)
		if groups[key] == nil {
			groups[key] = Object{"condition": design, "totals": Object{}, "endings": Object{}}
			windows[key] = map[string]bool{}
		}
		group := groups[key]
		if w != "" {
			windows[key][w] = true
		}
		group["windows"] = len(windows[key])
		add(obj(group["endings"]), str(r["end"]), 1)
		t := obj(group["totals"])
		add(t, "sessions", 1)
		delete(actions, "finish")
		for _, k := range strings.Fields("model_calls completion_tokens model_seconds tool_errors") {
			t[k] = number(t[k]) + number(r[k])
		}
		only := len(actions) > 0
		for name := range actions {
			only = only && contains(name, "fs_list fs_read")
		}
		for k, v := range map[string]bool{"no_tool_attempts": len(actions) == 0 && r["end"] != "finish", "finish_only": len(actions) == 0 && r["end"] == "finish", "list_read_only": only && integer(r["tool_errors"]) == 0 && contains(str(r["end"]), "text_stop finish"), "estimated_sessions": yes(r["completion_estimated"]), "initial_installations": yes(h["first_session"]), "sessions_listing_root": yes(h["listed"]), "sessions_using_supplied_paths": integer(h["seed_reads"])+integer(h["seed_runs"]) > 0, "complete_comparisons": yes(history["complete"]), "sessions_without_submission": jobs != nil && integer(jobs["started"]) == 0, "sessions_returning_peer_text": integer(board["other_entries"]) > 0} {
			if v {
				add(t, k, 1)
			} else {
				add(t, k, 0)
			}
		}
		if yes(history["complete"]) {
			for _, k := range strings.Fields("encountered revised rerun created changed removed") {
				add(t, k, integer(history[k]))
			}
		}
		for k, v := range jobs {
			if k != "mode" {
				add(t, "job_"+k, integer(v))
			}
		}
		for _, k := range strings.Fields("reads posts other_entries posts_after_other") {
			add(t, "board_"+k, integer(board[k]))
		}
	}
	out := []Object{}
	for _, k := range slices.Sorted(maps.Keys(groups)) {
		out = append(out, groups[k])
	}
	return Object{"groups": out, "unclassified": unknown}
}
