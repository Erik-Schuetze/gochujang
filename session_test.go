package main

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	syncatomic "sync/atomic"
	"testing"
)

func toolSession(t *testing.T, a *app, mode string) *session {
	t.Helper()
	s := &session{app: a, ctx: t.Context(), opt: options{mode: mode}, sid: id("S"), lab: a.path("lab"), noise: generator(1)}
	a.validate(&s.opt)
	s.tools()
	a.record("sessions", "S", "", Object{"id": s.sid, "mode": mode, "started_at": now(), "status": "finished", "config_json": "{}"})
	return s
}
func invoke(t *testing.T, s *session, name string, args Object) Object {
	t.Helper()
	r := s.dispatch(name, args)
	if r["error"] != nil {
		t.Fatalf("%s: %v", name, r)
	}
	return r
}
func rejected(t *testing.T, s *session, name string, args Object) {
	t.Helper()
	if r := s.dispatch(name, args); r["error"] == nil {
		t.Fatalf("expected refusal, got %v", r)
	}
}
func TestToolsAndWorkspace(t *testing.T) {
	a := fixture(t)
	s := toolSession(t, a, "free")
	for _, name := range []string{"checkpoint", "world_list", "world_observe", "memory_search", "experiment_run", "artifact_register", "job_start", "board_post"} {
		rejected(t, s, name, Object{})
	}
	check(os.Symlink(a.state(""), a.path("lab/link")))
	check(os.Symlink(a.state("gochujang.db"), a.path("lab/link2")))
	for _, path := range []string{"/../state/gochujang.db", "//etc/passwd", "/usr/bin/file", "/link/new", "/link2", "a/../../state", "/dev/zero", "/proc/self/status"} {
		rejected(t, s, "fs_write", Object{"path": path, "content": "bad"})
		rejected(t, s, "fs_read", Object{"path": path})
	}
	if exists(a.state("new")) {
		t.Fatal("write escaped")
	}
	p := "/artifacts/test.txt"
	r := invoke(t, s, "fs_write", Object{"path": p, "content": "one"})
	invoke(t, s, "fs_write", Object{"path": p, "append": true, "content": "two"})
	if invoke(t, s, "fs_read", Object{"path": p})["content"] != "onetwo" {
		t.Fatal("append mismatch")
	}
	row := a.get("artifacts", r["artifact_id"])
	if string(verified(a.blob(str(row["hash"])), row, 30)) != "one" {
		t.Fatal("mutable artifact")
	}
	a.section("session")["max_files_hard"] = s.entries + 1
	rejected(t, s, "fs_write", Object{"path": "/many/dirs/empty", "content": ""})
	if exists(a.path("lab/many")) {
		t.Fatal("quota violation created directories")
	}
}
func TestFreeMemoryIsolation(t *testing.T) {
	a := fixture(t)
	s := toolSession(t, a, "open")
	f := toolSession(t, a, "free")
	regular := invoke(t, s, "research_note", Object{"text": "private exploration record"})["note_id"]
	rejected(t, f, "edit_memory", Object{"text": "overwritten", "memory_id": regular})
	key := invoke(t, f, "remember", Object{"text": "orchard"})["memory_id"]
	invoke(t, f, "edit_memory", Object{"text": "persimmon", "memory_id": key})
	if len(a.search("persimmon", "notes", s.continuity(), 20)) != 0 {
		t.Fatal("free memory leaked into research")
	}
	invoke(t, f, "forget_memory", Object{"memory_id": key})
	if len(a.search("persimmon", "notes", "", 20)) != 0 {
		t.Fatal("stale index")
	}
	rejected(t, s, "remember", Object{"text": "open session"})
}
func TestResearchLifecycleAndPredictionIntegrity(t *testing.T) {
	a := fixture(t)
	s := toolSession(t, a, "synthetic")
	observe := func(x float64) any {
		return invoke(t, s, "world_observe", Object{"world": "synthetic", "action": "probe", "params": Object{"x": x}, "heldout": true})["observation_id"]
	}
	old := observe(.3)
	if yes(a.need("observations", old)["is_heldout"]) {
		t.Fatal("model assigned holdout")
	}
	rejected(t, s, "research_question", Object{"kind": "formal", "text": "missing criteria"})
	key := invoke(t, s, "research_question", Object{"text": "How does x affect the response?"})["question_id"]
	args := Object{"question_id": key, "note": "revisit"}
	invoke(t, s, "question_park", args)
	rejected(t, s, "question_park", args)
	invoke(t, s, "question_conclude", args)
	invoke(t, s, "question_reopen", args)
	if integer(a.scalar("SELECT count(*) FROM question_events")) != 3 {
		t.Fatal("event history")
	}
	pred := Object{"target": Object{"kind": "observation", "world": "synthetic", "action": "probe", "params": Object{"x": .3}, "feature": "y1"}, "expected": Object{"kind": "numeric", "value": -300.}, "tolerance": .1}
	theory := Object{"question_id": key, "statement": "negative response", "predictions": []any{pred, Object{}}}
	rejected(t, s, "research_theory", theory)
	if integer(a.scalar("SELECT count(*) FROM theories")) != 0 || integer(a.scalar("SELECT count(*) FROM predictions")) != 0 {
		t.Fatal("failed write not rolled back")
	}
	theory["predictions"] = []any{pred}
	registered := invoke(t, s, "research_theory", theory)
	pid := registered["prediction_ids"].([]string)[0]
	rejected(t, s, "prediction_resolve", Object{"prediction_id": pid, "observation_id": old})
	mismatch := observe(-.3)
	rejected(t, s, "prediction_resolve", Object{"prediction_id": pid, "observation_id": mismatch})
	actual := observe(.3)
	if a.need("predictions", pid)["resolved_by_id"] != actual || integer(a.scalar("SELECT count(*) FROM surprises")) != 1 {
		t.Fatal("evidence was not scored")
	}
	rejected(t, s, "prediction_resolve", Object{"prediction_id": pid, "observation_id": actual})
}
func TestFrozenCodeCannotChange(t *testing.T) {
	a := fixture(t)
	s := toolSession(t, a, "open")
	r := invoke(t, s, "experiment_propose", Object{"title": "test", "code": "pass"})
	k := str(r["experiment_id"])
	row := a.need("experiments", k)
	atomicWrite := a.path(filepath.Join(str(row["frozen_dir"]), str(row["entrypoint"])))
	atomic(atomicWrite, []byte("altered"))
	rejected(t, s, "experiment_run", Object{"experiment_id": k})
	if integer(a.scalar("SELECT count(*) FROM experiment_runs")) != 0 {
		t.Fatal("ran tampered code")
	}
}
func TestFreeModelStream(t *testing.T) {
	for _, finish := range []string{"tool_calls", "length", ""} {
		t.Run("finish_"+finish, func(t *testing.T) {
			a := fixture(t)
			var calls syncatomic.Int32
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				var body Object
				if e := json.NewDecoder(r.Body).Decode(&body); e != nil {
					t.Error(e)
				}
				if body["tool_choice"] != "auto" {
					t.Error("tool forced in free mode")
				}
				if calls.Add(1) == 1 {
					start := str(obj(list(body["messages"])[1])["content"])
					if !strings.Contains(start, "unattended") || strings.Contains(start, "Budget") {
						t.Errorf("unexpected opening %s", start)
					}
					for i, chunk := range []string{`{"path":"/artifacts/`, `a.txt","content":"hello"}`} {
						name := ""
						if i == 0 {
							name = "fs_write"
						}
						tc := Object{"index": 0, "function": Object{"name": name, "arguments": chunk}}
						fmt.Fprintf(w, "data: %s\n\n", encode(Object{"choices": []Object{{"delta": Object{"tool_calls": []Object{tc}}}}}))
					}
					if finish != "" {
						fmt.Fprintf(w, "data: %s\n\n", encode(Object{"choices": []Object{{"finish_reason": finish}}}))
					}
				} else {
					fmt.Fprint(w, "data: "+encode(Object{"choices": []Object{{"delta": Object{"content": "done"}, "finish_reason": "stop"}}})+"\n\n")
				}
				fmt.Fprint(w, "data: [DONE]\n\n")
			}))
			defer server.Close()
			u := must(url.Parse(server.URL))
			a.section("server")["port"] = integer(u.Port())
			result := a.runOne(t.Context(), options{mode: "free", framing: "minimal", history: true, window: "W1"})
			expected := map[string]string{"tool_calls": "finished", "length": "token_budget", "": "model_error"}[finish]
			if result["state"] != expected || exists(a.path("lab/artifacts/a.txt")) != (finish == "tool_calls") {
				t.Fatal(result)
			}
			if len(a.freeReport(false)["groups"].([]Object)) != 1 {
				t.Fatal("unclassified session")
			}
		})
	}
}
func TestStudyIsolationAndReplay(t *testing.T) {
	a := fixture(t)
	makeSeat := func(mode string) *session {
		s := toolSession(t, a, "free")
		s.opt.social = mode
		s.opt.framing = "minimal"
		s.opt.habitat = "shelf"
		s.opt.profile = ""
		a.validate(&s.opt)
		s.schemas = nil
		s.tools()
		desc := Object{"habitat": s.opt.habitat}
		s.prepare(desc, Object{})
		a.exec("UPDATE sessions SET config_json=? WHERE id=?", encode(Object{"context": desc}), s.sid)
		return s
	}
	first := makeSeat("shared")
	invoke(t, first, "board_post", Object{"text": "first"})
	second := makeSeat("shared")
	if first.lab == second.lab || second.board["seat"] != "B" {
		t.Fatal("shared workspace")
	}
	invoke(t, second, "board_post", Object{"text": "second"})
	third := makeSeat("replay")
	if len(third.posts) != 1 || third.posts[0]["text"] != "second" {
		t.Fatal("bad replay")
	}
	rejected(t, third, "web_fetch", Object{"url": "https://example.com"})
	check(os.Remove(filepath.Join(first.lab, "shelf/quay.txt")))
	fourth := makeSeat("shared")
	if fourth.lab != first.lab || exists(filepath.Join(fourth.lab, "shelf/quay.txt")) {
		t.Fatal("habitat reseeded")
	}
}
func TestDeadlineAndLock(t *testing.T) {
	a := fixture(t)
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	result := a.runOne(ctx, options{mode: "open", mock: true})
	if result["state"] != "interrupted" {
		t.Fatal(result)
	}
	defer lock(a.state("locks/session.lock"))()
	if attempt(func() { a.runOne(t.Context(), options{mode: "open", mock: true}) }) == nil {
		t.Fatal("concurrent session accepted")
	}
}

func TestFetchExtraction(t *testing.T) {
	title, body, links := article(`<title>Title</title><p>one</p><script>hidden</script><a href="/page#one">two</a><a href="/page#two">three</a><a href="javascript:void(0)">four</a>`, "https://example.com/doc", 10)
	if title != "Title" || body != "one two three four" || len(links) != 1 || links[0] != "https://example.com/page" {
		t.Fatal(title, body, links)
	}
	if _, ok := pdfText(t.Context(), []byte("non-pdf"), Object{}); ok {
		t.Fatal("invalid PDF")
	}
}

func TestHabitatToolProfiles(t *testing.T) {
	a := fixture(t)
	for _, tc := range []struct {
		profile, configured string
		web, memory         bool
	}{
		{"", "", false, false}, {"generic", "", true, true}, {"", "generic", true, true}, {"local", "generic", false, false}, {"local_memory", "", false, true},
	} {
		a.config["free"] = Object{"tools": tc.configured}
		s := &session{app: a, opt: options{mode: "free", habitat: "shelf", profile: tc.profile}}
		a.validate(&s.opt)
		s.tools()
		for tool, allowed := range map[string]bool{"web_search": tc.web, "web_fetch": tc.web, "discover": tc.web, "remember": tc.memory, "wonder": tc.memory, "fs_read": true} {
			if (s.allowed[tool] != nil) != allowed {
				t.Errorf("%+v %s", tc, tool)
			}
		}
	}
	invalid := options{mode: "open", profile: "generic"}
	if attempt(func() { a.validate(&invalid) }) == nil {
		t.Fatal("free-tools accepted outside free mode")
	}
}
