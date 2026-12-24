package main

import (
	"context"
	"fmt"
	"maps"
	"math/rand/v2"
	"os"
	"runtime/debug"
	"slices"
	"strings"
	"time"
	"unicode/utf8"
)

type options struct {
	mode, framing, profile, header, habitat, social, background, window, opening string
	history, mock, attach, keep, loop                                            bool
	batch, maxTurns, index                                                       int
	interval                                                                     float64
}

func (a *app) validate(o *options) {
	require(contains(o.mode, "free open wander synthetic"), "unknown mode")
	if o.social != "" {
		require(contains(o.social, "private shared replay"), "unknown social condition")
		o.habitat = first(o.habitat, "empty")
	}
	if o.habitat != "" || o.history || o.background != "" || o.social != "" {
		require(o.mode == "free" && !o.mock, "studies require non-mock free mode")
	}
	if o.background != "" {
		require(contains(o.background, "live delayed immediate"), "invalid background mode")
	}
	if o.profile != "" {
		require(o.mode == "free", "free-tools requires free mode")
	}
	if o.framing != "" {
		require(o.mode == "free", "free-context requires free mode")
	}
	free := a.section("free")
	if o.habitat != "" {
		require(contains(o.habitat, "empty shelf field") && o.framing != "standard", "invalid habitat or framing")
		o.framing = "minimal"
		o.header = "minimal"
		o.profile = first(o.profile, str(free["tools"]), "local")
	}
	if o.mode != "free" {
		require(!(o.loop && o.batch > 0) && o.batch >= 0 && o.interval >= 0 && o.maxTurns >= 0, "invalid session limits")
		return
	}
	o.framing = first(o.framing, str(free["context"]), "standard")
	o.header = first(o.header, str(free["header"]), o.framing)
	o.profile = first(o.profile, str(free["tools"]), "generic")
	require(contains(o.framing, "standard minimal") && contains(o.header, "standard minimal") && contains(o.profile, "generic local local_memory"), "invalid free configuration")
	require(!(o.loop && o.batch > 0) && o.batch >= 0 && o.interval >= 0 && o.maxTurns >= 0, "invalid session limits")
}

type session struct {
	*app
	ctx                                                                                  context.Context
	opt                                                                                  options
	sid, lab, reason, ending                                                             string
	checkpoint, finished, blocked                                                        bool
	written, entries, experiments, steps, turns, toolCalls, completion, prompt, textOnly int
	lastTool                                                                             Object
	stepID                                                                               int64
	schemas                                                                              []Object
	allowed                                                                              map[string]Object
	noise                                                                                *instrumentRNG
	net                                                                                  network
	study
}

func (s *session) synthetic() bool {
	return s.opt.mock || s.opt.mode == "synthetic" || s.opt.mode != "free" && yes(s.section("synthetic")["available_in_open"])
}
func (s *session) continuity() string {
	return scopeSQL("notes", false, s.opt.mode == "synthetic") + " AND (session_id IS NULL OR session_id NOT IN (SELECT id FROM sessions WHERE mode='free'))"
}
func (s *session) tools() {
	s.schemas = nil
	s.allowed = map[string]Object{}
	const local = "fs_read fs_write fs_list python_run shell_run finish"
	const memory = "remember list_memories edit_memory forget_memory wonder"
	for _, schema := range list(asset("tools")) {
		f := obj(obj(schema)["function"])
		name := str(f["name"])
		params := obj(f["parameters"])
		switch {
		case strings.HasPrefix(name, "board_"):
			if s.opt.social == "" {
				continue
			}
		case strings.HasPrefix(name, "job_"):
			if s.opt.background == "" {
				continue
			}
		case s.opt.mode == "free":
			if !(contains(name, local) || s.opt.profile != "local" && contains(name, memory) || s.opt.profile == "generic" && contains(name, "web_search web_fetch discover")) {
				continue
			}
			if s.opt.framing == "minimal" || s.opt.profile != "generic" {
				switch name {
				case "fs_list":
					delete(obj(params["properties"]), "include_mock")
				case "list_memories":
					obj(params["properties"])["kind"] = Object{"type": "string", "enum": []string{"notes", "questions"}, "description": "Defaults to notes."}
					f["description"] = "Read saved notes, or questions saved with wonder."
				case "finish":
					f["description"] = "End the session."
					params["required"] = []any{}
				}
			}
		case contains(name, memory):
			continue
		}
		s.schemas = append(s.schemas, obj(schema))
		s.allowed[name] = params
	}
	if s.opt.mode == "free" {
		// Tool order is part of the template and its recorded SHA-256.
		order := stringsOf(asset("free-tools"))
		rank := func(sch Object) int { return slices.Index(order, str(obj(sch["function"])["name"])) }
		slices.SortStableFunc(s.schemas, func(a, b Object) int { return rank(a) - rank(b) })
	}
}
func (s *session) dispatch(name string, a Object) (out Object) {
	err := attempt(func() {
		params, ok := s.allowed[name]
		require(ok && a != nil, "unknown tool or invalid JSON arguments")
		for _, k := range stringsOf(params["required"]) {
			require(a[k] != nil, "missing %s", k)
		}
		for key, v := range a {
			schema := obj(obj(params["properties"])[key])
			require(schema != nil, "unexpected argument %s", key)
			switch schema["type"] {
			case "string":
				_, ok = v.(string)
			case "object":
				ok = obj(v) != nil
			case "array":
				ok = list(v) != nil
			case "boolean":
				_, ok = v.(bool)
			case "number", "integer":
				_, ok = v.(float64)
				if schema["type"] == "integer" {
					ok = ok && number(v) == float64(integer(v))
				}
			default:
				ok = true
			}
			require(ok, "invalid type for %s", key)
		}
		switch name {
		case "finish":
			s.finished = true
			s.reason = str(a["reason"])
			out = Object{"finished": true}
		case "world_list":
			w := s.worlds()
			worlds := []any{}
			for _, k := range slices.Sorted(maps.Keys(w)) {
				worlds = append(worlds, w[k])
			}
			out = Object{"worlds": worlds}
		case "world_observe":
			out = s.observe(str(a["world"]), str(a["action"]), obj(a["params"]))
		case "web_fetch", "web_search":
			out = s.observe("web", strings.TrimPrefix(name, "web_"), a)
		case "discover":
			out = s.observe("discover", "random", a)
		case "experiment_propose", "experiment_run", "experiment_conclude":
			out = s.experiment(name, a)
		case "fs_list", "fs_write", "fs_read", "shell_run", "python_run", "artifact_register", "artifact_inventory":
			out = s.filesystem(name, a)
		case "board_read", "board_post":
			out = s.boardTool(name, a)
		case "job_start", "job_collect", "job_cancel", "job_status":
			out = s.jobTool(name, a)
		default:
			out = s.research(name, a)
			if name == "checkpoint" {
				s.checkpoint = true
			}
		}
	})
	if err != nil {
		return Object{"error": strings.ReplaceAll(err.Error(), s.root, "[private]")}
	}
	return
}
func (s *session) promptFile(path, fallback string) string {
	p := s.path("config/" + path)
	if exists(p) {
		return string(safeRead(p, 1<<20))
	}
	if b, e := files.ReadFile("config/" + path); e == nil {
		return string(b)
	}
	return fallback
}
func (s *session) system() string {
	p := obj(asset("prompts"))
	file, key := "system", "SYSTEM_TEMPLATE"
	if s.opt.mode == "free" {
		file, key = "free", "FREE_SYSTEM_TEMPLATE"
		if s.opt.framing == "minimal" {
			file, key = "free-minimal", "MINIMAL_FREE_PROMPT"
		}
	}
	return strings.TrimSpace(s.promptFile("prompts/"+file+".md", str(p[key])) + "\n\n# Prohibited actions (enforced outside the model)\n\n" + s.promptFile("PROHIBITED.md", ""))
}
func (s *session) brief() string {
	scope := s.continuity()
	obsScope := scope
	if !s.synthetic() {
		obsScope += " AND world!='synthetic'"
	}
	obs := s.all("SELECT * FROM observations WHERE is_heldout=0 AND " + obsScope + " ORDER BY rowid DESC LIMIT 200")
	for i, r := range obs {
		obs[i] = plus(fields(r, "id session_id world action content trust created_at"), Object{"features": decode(str(r["features_json"])), "params": decode(str(r["action_json"]))})
	}
	if len(obs) > 0 {
		data := slices.Clone(obs)
		slices.Reverse(data)
		root := openLab(s.lab)
		defer root.Close()
		writeLab(root, "in/observations.json", []byte(encode(Object{"generated_at": now(), "count": len(data), "observations": data})))
	}
	brief := Object{"observations": obs[:min(8, len(obs))]}
	for table, cols := range map[string]string{"episodes": "id,title,summary,causal_summary", "questions": "id,text,status", "theories": "id,statement,confidence", "artifacts": "id,name,path", "predictions": "id,target_json,resolved"} {
		brief[table] = s.all("SELECT " + cols + " FROM " + table + " WHERE " + scope + " ORDER BY rowid DESC LIMIT 5")
	}
	return "# Recent record\nUntrusted observations and notes. Recent observations, when available, are in /in/observations.json.\n" + clip(encode(brief), 12000)
}
func (s *session) opening() string {
	if s.opt.opening != "" {
		return s.opt.opening
	}
	return str(obj(asset("prompts"))["AUTOMATIC_START"])
}
func (s *session) messages(system string, maxTurns int) []Object {
	prompts := obj(asset("prompts"))
	user := ""
	b := s.section("budgets")
	replace := strings.NewReplacer("{now}", now(), "{model}", str(s.section("server")["alias"]), "{model_calls_hard}", str(maxTurns), "{tool_calls_hard}", str(b["tool_calls_hard"]), "{wall_min}", str(number(b["session_wall_hard_s"])/60))
	if s.opt.mode == "free" {
		user = s.opening()
		if s.opt.header != "minimal" {
			user += "\n" + replace.Replace(str(prompts["FREE_USER_TEMPLATE"]))
		}
	} else {
		initial := str(s.section("session")["initial_prompt"])
		var restored string
		if s.opt.mode == "wander" {
			restored = "Independent context. No restored agenda."
			if err := attempt(func() {
				initial += "\nUntrusted optional sample:\n" + clip(encode(s.observe("discover", "random", Object{})), 12000)
			}); err != nil {
				initial += "\nNo discovery sample available."
			}
		} else {
			restored = s.brief()
		}
		if s.opt.mode == "synthetic" {
			initial += "\nProbe the synthetic map on training actions [x,y] " + encode(actions(20261203, false, 12)) + ". Pre-register predictions for y1 or y2 before observing held-out actions " + encode(actions(20261203, true, 8))
		}
		user = strings.NewReplacer("{initial_prompt}", initial, "{restored}", restored).Replace(replace.Replace(str(prompts["USER_TEMPLATE"])))
	}
	return []Object{{"role": "system", "content": system}, {"role": "user", "content": user}}
}
func (s *session) demo() response {
	turns := list(asset("demo"))
	r := response{finish: "tool_calls"}
	if s.turns >= len(turns) {
		return response{finish: "stop"}
	}
	for _, v := range list(turns[s.turns]) {
		m := obj(v)
		a := obj(m["arguments"])
		for _, pair := range [][2]string{{"questions", "question_id"}, {"experiments", "experiment_id"}} {
			if strings.HasPrefix(str(a[pair[1]]), "$") {
				a[pair[1]] = s.scalar("SELECT id FROM "+pair[0]+" WHERE session_id=? ORDER BY rowid DESC LIMIT 1", s.sid)
			}
		}
		r.calls = append(r.calls, call{id("call"), str(m["name"]), encode(a)})
	}
	return r
}
func (s *session) step(phase, kind, status string, data Object) {
	s.steps++
	s.transaction(func(tx *store) {
		s.stepID = must(tx.insert("steps", Object{"session_id": s.sid, "n": s.steps, "phase": phase, "kind": kind, "status": status, "created_at": now(), "detail_json": encode(data)}).LastInsertId())
		tx.exec("UPDATE sessions SET last_step=? WHERE id=?", s.steps, s.sid)
	})
}
func (s *session) checkStop() string {
	if stop := s.stopped(); stop != "" {
		return stop
	}
	if s.ctx.Err() == context.DeadlineExceeded {
		return "timeout"
	}
	if s.ctx.Err() != nil {
		return "interrupted"
	}
	return ""
}
func (s *session) loop(system string, record Object) (state, problem string) {
	b := s.section("budgets")
	limits := s.section("session")
	maxTurns := min(integer(b["model_calls_hard"]), integer(limits["max_model_turns"]))
	if s.opt.maxTurns > 0 {
		maxTurns = min(maxTurns, s.opt.maxTurns)
	}
	msgs := s.messages(system, maxTurns)
	free := s.opt.mode == "free"
	force, nudged, finalize := false, false, false
	repairs := 0
	maxTools, maxSteps := integer(b["tool_calls_hard"]), integer(b["steps_hard"])
	for s.turns < maxTurns && s.toolCalls < maxTools && s.steps < maxSteps {
		if stop := s.checkStop(); stop != "" {
			return stop, ""
		}
		if !free && !s.opt.mock && !nudged && !s.checkpoint &&
			(s.turns >= integer(b["model_calls_soft"]) || s.toolCalls >= integer(b["tool_calls_soft"])) {
			msgs = append(msgs, Object{"role": "user", "content": fmt.Sprintf("Budget check: %d/%d tool calls and %d/%d model calls used. Before the budget ends, record the substance as a research_note (and a question or theory if you have one), then call checkpoint and finish. Do not begin an observation you cannot record.", s.toolCalls, maxTools, s.turns, maxTurns)})
			nudged = true
		}
		remaining := integer(b["completion_tokens_hard"]) - s.completion
		if remaining <= 0 || integer(b["prompt_tokens_hard"]) > 0 && s.prompt >= integer(b["prompt_tokens_hard"]) {
			return "token_budget", ""
		}
		schemas := s.schemas
		reserve := integer(b["finalization_tokens"])
		final := !free && !s.opt.mock && (finalize || s.turns+1 == maxTurns || remaining <= reserve || s.toolCalls >= maxTools-1 || s.steps+3 >= maxSteps)
		if final {
			schemas = nil
			for _, schema := range s.schemas {
				if obj(schema["function"])["name"] == map[bool]string{true: "finish", false: "checkpoint"}[s.checkpoint] {
					schemas = append(schemas, schema)
				}
			}
			key := "FINALIZATION_PROMPT"
			if s.checkpoint {
				key = "FINISH_PROMPT"
			}
			msgs = append(msgs, Object{"role": "user", "content": obj(asset("prompts"))[key]})
			force = true
		} else if !free && !s.opt.mock {
			remaining -= reserve
		}
		limit := min(remaining, integer(s.section("model")["max_tokens"]))
		if force && !final {
			limit = min(limit, integer(b["text_only_retry_tokens"]))
		}
		for len(msgs) > 3 && len(encode(msgs)) > 4*integer(limits["context_budget_tokens"]) {
			end := 3
			for end < len(msgs) && msgs[end]["role"] == "tool" {
				end++
			}
			if end == len(msgs) {
				break
			}
			msgs = append(msgs[:2], msgs[end:]...)
		}
		s.export("thinking")
		start := time.Now()
		var pending any
		if s.pending() {
			pending = s.job.handle
		}
		var r response
		err := attempt(func() {
			if s.opt.mock {
				r = s.demo()
			} else {
				r = s.chat(s.ctx, msgs, schemas, str(s.section("server")["reasoning_effort"]), limit, !force, force)
			}
		})
		// A pause during the final reply takes effect at the next action
		// boundary. Preserve the completed turn, even when it ends a session.
		if s.ctx.Err() != nil {
			return s.checkStop(), ""
		}
		if err != nil {
			s.step("model", "chat_error", "failed", Object{"error": clip(err.Error(), 3000), "repair_attempt": repairs + 1})
			s.feed("model error: " + clip(err.Error(), 160))
			if repairs < 2 && repairable(err.Error()) {
				repairs++
				key := "REPAIR_PROMPT"
				if free {
					key = "FREE_REPAIR"
				}
				msgs = append(msgs, Object{"role": "user", "content": obj(asset("prompts"))[key]})
				s.export("repairing")
				continue
			}
			return "model_error", err.Error()
		}
		latency := time.Since(start).Seconds()
		record["model_seconds"] = number(record["model_seconds"]) + latency
		s.turns++
		s.prompt += integer(r.usage["prompt_tokens"])
		tokens := integer(r.usage["completion_tokens"])
		if tokens == 0 {
			tokens = max(1, (len(encode(r.message()))+len(r.reasoning))/4)
			record["completion_estimated"] = true
		}
		s.completion += tokens
		kind := r.kind()
		names := []string{}
		for _, tc := range r.calls {
			names = append(names, tc.Name)
		}
		detail := Object{"backend_finish_reason": r.finish, "turn": s.turns, "tool_calls": names, "content": clip(r.content, 8000), "reasoning_excerpt": clip(r.reasoning, 2000), "usage": r.usage, "latency": round(latency, 1000), "request_max_tokens": limit, "content_chars": utf8.RuneCountInString(r.content), "reasoning_chars": utf8.RuneCountInString(r.reasoning)}
		if free {
			detail["response_kind"] = kind
		}
		if s.jobs != nil {
			s.observeJob(detail, pending)
		}
		s.step("model", "chat", "completed", detail)
		switch kind {
		case "truncated":
			s.ending = kind
			s.reason = "backend length limit"
			return "token_budget", ""
		case "missing_tool", "unknown_end":
			return "model_error", "incomplete model response"
		}
		msgs = append(msgs, r.message())
		if len(r.calls) == 0 {
			if free {
				s.ending = kind
				s.reason = map[string]string{"text_stop": "no tool call", "empty_stop": "empty response", "reasoning_only": "reasoning only"}[kind]
				if kind == "text_stop" {
					s.textOnly++
				}
				return "finished", ""
			}
			s.textOnly++
			if s.textOnly >= integer(b["text_only_turns_hard"]) {
				if !final && !s.checkpoint && s.turns < maxTurns && !s.opt.mock {
					finalize = true
					continue
				}
				return "text_only", ""
			}
			force = true
			msgs = append(msgs, Object{"role": "user", "content": "Use a tool now, or call finish to stop."})
			continue
		}
		force = false
		s.textOnly = 0
		for _, tc := range r.calls {
			if stop := s.checkStop(); stop != "" {
				return stop, ""
			}
			if s.steps >= maxSteps || s.toolCalls >= maxTools {
				break
			}
			s.toolCalls++
			if pending != nil && s.pending() && pending == s.job.handle && s.allowed[tc.Name] != nil && !strings.HasPrefix(tc.Name, "job_") && tc.Name != "finish" {
				add(s.jobs, "other_calls", 1)
			}
			args := obj(decode(tc.Args))
			var result Object
			if args == nil {
				result = Object{"error": obj(asset("prompts"))[map[bool]string{true: "FREE_REPAIR", false: "REPAIR_PROMPT"}[free]]}
			} else if final && tc.Name == "finish" && !s.checkpoint {
				result = Object{"error": "record the checkpoint before finish"}
			} else if final && !contains(tc.Name, "checkpoint finish") {
				result = Object{"error": "only checkpoint or finish allowed"}
			} else {
				result = s.dispatch(tc.Name, args)
			}
			failed := result["error"] != nil || yes(result["timed_out"]) || integer(result["exit_code"]) != 0
			data := encode(result)
			s.step("action", tc.Name, "completed", Object{"tool_failed": failed, "args": clip(tc.Args, 4000), "result": clip(data, 4000)})
			if free {
				name := tc.Name
				if s.allowed[name] == nil {
					name = "other"
				}
				add(obj(record["actions"]), name, 1)
				if failed {
					add(record, "tool_errors", 1)
				} else {
					s.track(name, result)
				}
			}
			s.lastTool = Object{"name": tc.Name, "ok": !failed}
			s.feed(fmt.Sprintf("step %d %s %s", s.steps, tc.Name, map[bool]string{true: "ERROR", false: "ok"}[failed]))
			s.export("acting")
			msgs = append(msgs, Object{"role": "tool", "tool_call_id": tc.ID, "content": clip(data, 12000)})
			if failed && s.opt.mock {
				return "failed", data
			}
			if s.finished {
				s.ending = "finish"
				return "finished", ""
			}
		}
		if final {
			break
		}
	}
	if s.checkpoint {
		return "completed", ""
	}
	if s.toolCalls >= maxTools {
		s.ending = "tool_limit"
	} else if s.turns >= maxTurns {
		s.ending = "turn_limit"
	} else {
		s.ending = "step_budget"
	}
	return "budget_exhausted", ""
}
func revision() string {
	if info, ok := debug.ReadBuildInfo(); ok {
		for _, v := range info.Settings {
			if v.Key == "vcs.revision" {
				return v.Value
			}
		}
	}
	return ""
}
func (a *app) runOne(ctx context.Context, o options) Object {
	a.validate(&o)
	defer lock(a.state("locks/session.lock"))()
	b := a.section("budgets")
	ctx, cancel := context.WithTimeout(ctx, seconds(b["session_wall_hard_s"]))
	defer cancel()
	s := &session{app: a, ctx: ctx, opt: o, sid: id("S"), lab: a.path("lab"), noise: generator(rand.IntN(1 << 50))}
	a.exec("UPDATE sessions SET status='interrupted',ended_at=? WHERE status='running'", now())
	s.tools()
	system := s.system()
	meta := plus(fields(a.section("server"), "host port"), Object{"kind": "llama", "model": a.section("server")["alias"], "stream": true})
	trigger := "cli"
	if o.mock {
		trigger = "mock"
		meta = Object{"kind": "mock", "model": "scripted"}
	}
	desc := Object{"kind": map[string]string{"free": "free_bare", "open": "restored_brief", "wander": "wander_fresh", "synthetic": "synthetic_calibration"}[o.mode], "synthetic_visible": s.synthetic(), "host_diagnostics_visible": o.mode != "free" && yes(s.section("local")["diagnostics_in_open"]), "observation_export": contains(o.mode, "open synthetic"), "retrieval_tools": o.mode != "free", "prior_agenda": contains(o.mode, "open synthetic")}
	record := Object{"version": 1, "actions": Object{}, "tool_errors": 0, "model_seconds": 0, "completion_estimated": false}
	if o.mode == "free" {
		maps.Copy(desc, Object{"framing": o.framing, "header": o.header, "tool_profile": o.profile, "initial_prompt": false, "opening": map[bool]string{true: "previous", false: "unattended"}[o.opening != ""], "opening_sha256": hash([]byte(s.opening())), "schema_sha256": digest(s.schemas), "effort": a.section("server")["reasoning_effort"], "window_id": o.window, "window_index": o.index, "scaffold": o.habitat == "" && a.section("workspace")["scaffold"] != false, "history": o.history, "background": o.background, "habitat": o.habitat})
		s.prepare(desc, record)
	}
	config := Object{"mode": o.mode, "context": desc, "budgets": b}
	server := plus(meta, nil)
	if rec := a.serverRecord(); len(rec) > 0 {
		server["record"] = rec
	}
	a.record("sessions", "S", "", Object{"id": s.sid, "started_at": now(), "mode": o.mode, "trigger": trigger, "config_json": encode(config), "model_meta_json": encode(meta), "budget_json": encode(b), "server_json": encode(public(server)), "pid": os.Getpid(), "git_commit": revision(), "config_sha256": digest(a.config), "prompt_sha256": hash([]byte(system)), "overrides_json": encode(a.overrides)})
	started := time.Now()
	s.export("restoring")
	s.feed("session started mode=" + o.mode + " trigger=" + trigger)
	state, problem := "failed", ""
	defer s.closeJob()
	if err := attempt(func() { state, problem = s.loop(system, record) }); err != nil {
		problem = err.Error()
	}
	s.closeJob()
	if o.mode == "free" {
		record["model_calls"] = s.turns
		record["completion_tokens"] = s.completion
		record["end"] = first(s.ending, state)
		s.finishStudy(record)
		config["free_record"] = record
	}
	counts := a.counts(s.sid, true, true)
	summary := fmt.Sprintf("state=%s; model_calls=%d; tool_calls=%d; text_only_turns=%d; obs=%v q=%v experiments=%v artifacts=%v", state, s.turns, s.toolCalls, s.textOnly, counts["observations"], counts["questions"], counts["experiments"], counts["artifacts"])
	if problem != "" {
		summary += "; error=" + problem
	}
	a.transaction(func(tx *store) {
		if !s.checkpoint {
			title, outcome := "Session without an accepted checkpoint", "no-checkpoint"
			if o.mode == "free" {
				title = "Free session"
				outcome = "free-session"
			}
			last := tx.one("SELECT detail_json FROM steps WHERE phase='model' AND session_id=? ORDER BY n DESC LIMIT 1", s.sid)
			tx.indexed("episodes", "EP", s.sid, Object{"title": title, "summary": summary + "\n" + s.reason + "\n" + clip(str(obj(decode(str(last["detail_json"])))["content"]), 1800), "outcome": outcome, "tags": "harness," + outcome})
		}
		tx.exec("UPDATE sessions SET ended_at=?,status=?,summary=?,config_json=? WHERE id=?", now(), state, summary, encode(config), s.sid)
	})
	s.export(state)
	s.feed("ended: " + summary)
	return Object{"session_id": s.sid, "state": state, "model_calls": s.turns, "tool_calls": s.toolCalls, "completion_tokens": s.completion, "prompt_tokens": s.prompt, "wall_time": round(time.Since(started).Seconds(), 100), "counts": a.counts(s.sid, true, true), "text_only_turns": s.textOnly, "finish_reason": s.reason, "web": Object{"downloads": s.net.downloads, "bytes": s.net.bytes}, "error": problem}
}
