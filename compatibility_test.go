package main

import (
	"context"
	"encoding/base64"
	"encoding/json"
	"fmt"
	"math"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	syncatomic "sync/atomic"
	"syscall"
	"testing"
	"time"
)

// Hash of the ordered 20 tools sent by the Python CLI at c7e21ca.
const shelfToolsHash = "fa29845a58aa8a477f51f02e76966752a9e0e9d140916f081fda1d7990daee29"

func sendTurn(w http.ResponseWriter, text string, calls ...Object) {
	delta := Object{"content": text}
	finish := "stop"
	if len(calls) > 0 {
		delta["tool_calls"] = calls
		finish = "tool_calls"
	}
	fmt.Fprintf(w, "data: invalid\n\ndata: %s\n\ndata: [DONE]\n\n", encode(Object{"choices": []Object{{"delta": delta, "finish_reason": finish}}, "usage": Object{"completion_tokens": 12, "prompt_tokens": 50}}))
}

func TestSharedShelfLoop(t *testing.T) {
	root := t.TempDir()
	t.Setenv("GOCHUJANG_ROOT", root)
	t.Setenv("GOCHUJANG_PUBLISH_DISABLE_TRIGGER", "1")
	var calls, checks syncatomic.Int32
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/health" {
			checks.Add(1)
			fmt.Fprint(w, "{}")
			return
		}
		if r.URL.Path != "/v1/chat/completions" {
			http.NotFound(w, r)
			return
		}
		var payload Object
		if err := json.NewDecoder(r.Body).Decode(&payload); err != nil {
			t.Error(err)
			return
		}
		if digest(payload["tools"]) != shelfToolsHash || payload["tool_choice"] != "auto" {
			t.Error("wrong free tool contract")
		}
		msgs := list(payload["messages"])
		last := obj(msgs[len(msgs)-1])
		call := func(index int, name string, args Object) Object {
			return Object{"index": index, "id": "call" + str(index), "type": "function", "function": Object{"name": name, "arguments": encode(args)}}
		}
		switch calls.Add(1) {
		case 1:
			http.Error(w, "parse error in tool call arguments", 400)
		case 2:
			if last["content"] != obj(asset("prompts"))["FREE_REPAIR"] {
				t.Error("missing free repair")
			}
			sendTurn(w, "", call(0, "fs_list", Object{"path": "/"}), call(1, "board_post", Object{"text": "low tide"}), call(2, "wonder", Object{"text": "Where did the water go?"}))
		case 3:
			if obj(msgs[len(msgs)-3])["content"] != `{"entries":[{"dir":true,"name":"shelf","size":null}],"path":"/"}` {
				t.Error("unexpected minimal listing")
			}
			sendTurn(w, "done")
		case 4:
			sendTurn(w, "", call(0, "board_read", Object{}))
		default:
			if !strings.Contains(str(last["content"]), "low tide") {
				t.Error("shared board unavailable")
			}
			if err := os.WriteFile(filepath.Join(root, "state/PAUSE"), []byte("pause"), 0600); err != nil {
				t.Error(err)
			}
			sendTurn(w, "done")
		}
	}))
	defer server.Close()
	atomic(filepath.Join(root, "config/local.toml"), []byte("[server]\nattach=true\nport="+must(url.Parse(server.URL)).Port()+"\n[curation]\nenabled=false\n"))
	ctx, cancel := context.WithTimeout(t.Context(), 20*time.Second)
	defer cancel()
	if code := command(ctx, strings.Fields("run --loop --mode free --habitat shelf --history --free-tools generic --background live --social shared")); code != 0 || checks.Load() < 2 || calls.Load() != 5 {
		t.Fatalf("exit %d, health %d, turns %d", code, checks.Load(), calls.Load())
	}
	a := load(root)
	a.setup()
	defer a.close()
	rows := a.all("SELECT * FROM sessions ORDER BY rowid")
	if len(rows) != 2 || integer(a.scalar("SELECT count(*) FROM questions")) != 1 {
		t.Fatal("missing free session or question")
	}
	for i, r := range rows {
		cfg := obj(decode(str(r["config_json"])))
		context, record := obj(cfg["context"]), obj(cfg["free_record"])
		seat := []string{"A", "B"}[i]
		if context["seat"] != seat || context["opening"] != "unattended" || context["schema_sha256"] != shelfToolsHash || r["status"] != "finished" || obj(record["background"])["mode"] != "live" || obj(record["history"])["complete"] != true || !exists(a.state("pairs/shelf/shared/"+seat+"/continuity.json")) {
			t.Fatalf("session %d: %v", i, cfg)
		}
		if obj(decode(str(r["model_meta_json"])))["stream"] != true || obj(decode(str(r["server_json"])))["record"] == nil {
			t.Error("missing provenance")
		}
	}
	doc := readObject(a.state("status.json"))
	if integer(obj(obj(doc["budgets"])["tool_calls"])["used"]) != 1 || obj(doc["last_tool"])["name"] != "board_read" {
		t.Error("missing operator state")
	}
	for file, marker := range map[string]string{"status.md": "Open questions", "feed.md": "board_post", "journal.md": "board_read"} {
		if !strings.Contains(string(must(os.ReadFile(a.state(file)))), marker) {
			t.Errorf("%s missing %s", file, marker)
		}
	}
}

func TestObservatoryContract(t *testing.T) {
	h := service(t, fixture(t))
	for _, path := range []string{"/", "/v1/"} {
		idx := fetch(t, h, "GET", path, 200)
		if len(list(idx["endpoints"])) == 0 || idx["release"] == nil || idx["documentation"] == nil {
			t.Fatal("incomplete index")
		}
	}
	health := fetch(t, h, "GET", "/v1/health", 200)
	if len(list(health["checks"])) == 0 || obj(obj(health["api"])["bind"])["host"] == nil || obj(health["gochujang"])["stop_requested"] != false {
		t.Fatal("incomplete health response")
	}
	caps := fetch(t, h, "GET", "/v1/capabilities", 200)
	for _, key := range []string{"database", "authentication", "provenance", "limitations", "capabilities"} {
		if caps[key] == nil {
			t.Errorf("missing %s", key)
		}
	}
	for path, code := range map[string]string{"/v1/health?x=3": "unknown_query_parameter", "/v1/sessions?limit=1&limit=2": "duplicate_query_parameter"} {
		if obj(fetch(t, h, "GET", path, 400)["error"])["code"] != code {
			t.Error(path)
		}
	}
	fetch(t, h, "OPTIONS", "/v1/health", 405)
	h.origins = []string{"https://example.test"}
	for _, tc := range []struct {
		method, auth string
		status       int
	}{{"OPTIONS", "", 204}, {"GET", "bearer " + h.token, 200}, {"GET", "Bearer wrong", 401}} {
		req := httptest.NewRequest(tc.method, "/v1/health", nil)
		req.Header.Set("Origin", h.origins[0])
		req.Header.Set("Authorization", tc.auth)
		if tc.status == 401 {
			req.Header.Set("X-Api-Key", h.token)
		}
		w := httptest.NewRecorder()
		h.ServeHTTP(w, req)
		if w.Code != tc.status {
			t.Error(tc.method, w.Code)
		}
	}
}

func TestBackgroundTurnAccounting(t *testing.T) {
	s := &session{turns: 2}
	s.jobs = Object{}
	s.job = &background{turn: 1, handle: 1, done: make(chan struct{})}
	for i := 0; i < 2; i++ {
		detail := Object{}
		s.observeJob(detail, 1)
		if detail["job_pending_at_start"] != 1 || detail["job_pending_at_return"] != 1 {
			t.Error(detail)
		}
		s.turns++
	}
	close(s.job.done)
	s.observeJob(Object{}, nil)
	if integer(s.jobs["turns_pending"]) != 2 || integer(s.jobs["pending_after_turn"]) != 1 || integer(s.jobs["ready_before_turn"]) != 0 {
		t.Fatal(s.jobs)
	}
}

func TestIsolationLimits(t *testing.T) {
	for _, v := range []any{0, -1, "invalid", math.NaN(), math.Inf(1)} {
		if attempt(func() { timeoutFor(Object{"timeout_s": v}, 20) }) == nil {
			t.Errorf("accepted timeout %v", v)
		}
	}
	cfg := fixture(t).section("sandbox")
	limits := effectiveLimits(cfg, 100000)
	if number(limits["wall_s"]) > number(cfg["wall_hard_s"]) {
		t.Fatal(limits)
	}
	if !exists("/usr/bin/prlimit") {
		t.Skip("requires util-linux")
	}
	args := strings.Join(limitedArgv(limits, []string{"/usr/bin/true"}), " ")
	for _, flag := range []string{"--core=0", "--fsize=", "--as=", "--nproc=", "--cpu=", "-- /usr/bin/true"} {
		if !strings.Contains(args, flag) {
			t.Error(flag)
		}
	}
}

// Synthetic inputs and decisions captured from test_sync.SnapshotTests
// against scan_manifest on c7e21ca, including Unicode URL boundaries.
func TestManifestScreen(t *testing.T) {
	cases := map[string]bool{}
	check(json.Unmarshal(must(os.ReadFile("testdata/manifest-screen.json")), &cases))
	for v, want := range cases {
		if got := sensitive(encode(Object{"value": v})); got != want {
			t.Errorf("screen(%q) = %v, want %v", v, got, want)
		}
	}
	if !sensitive(base64.RawURLEncoding.EncodeToString([]byte("%252fetc%252fpasswd"))) {
		t.Error("nested encoding")
	}
	for _, v := range []string{"https://example.org/%252Fprivate/x", "a%09b", "https://example.org/path?signature=abc", "%zz%2fhome%2fname", "Bearer 12345678"} {
		if attempt(func() { screen(v) }) == nil {
			t.Errorf("outbound screen allowed %q", v)
		}
	}
}

func TestIdleCuration(t *testing.T) {
	a := fixture(t)
	s := toolSession(t, a, "open")
	a.section("curation")["enabled"] = true
	r := invoke(t, s, "fs_write", Object{"path": "/artifacts/notes.txt", "content": "low tide"})
	key := str(r["artifact_id"])
	row := a.get("artifacts", key)
	a.exec("UPDATE sessions SET ended_at=? WHERE id=?", now(), s.sid)
	var idle syncatomic.Bool
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/slots" {
			fmt.Fprintf(w, `[{"is_processing":%t}]`, !idle.Load())
			return
		}
		var payload Object
		if err := json.NewDecoder(r.Body).Decode(&payload); err != nil {
			t.Error(err)
			return
		}
		prompt := str(obj(list(payload["messages"])[1])["content"])
		if !strings.Contains(prompt, "<<<BEGIN UNTRUSTED ") || !strings.Contains(prompt, "<<<END UNTRUSTED ") {
			t.Error("missing fences")
		}
		if strings.Contains(prompt, "UNTRUSTED SESSION") {
			sendTurn(w, encode(Object{"session_id": s.sid, "title": "Low tide"}))
		} else {
			sendTurn(w, encode(Object{"artifact_id": key, "sha256": row["hash"], "recommendation": "eligible", "exhibition": "archive", "reason": "text notes"}))
		}
	}))
	defer server.Close()
	a.section("server")["port"] = integer(must(url.Parse(server.URL)).Port())
	release := lock(a.state("locks/session.lock"))
	if a.curate(t.Context(), false, 1)["skipped"] != "session-active" {
		t.Error("ignored session lock")
	}
	release()
	if a.curate(t.Context(), false, 1)["skipped"] != "model-unavailable" {
		t.Error("ignored busy slot")
	}
	idle.Store(true)
	report := a.curate(t.Context(), false, 1)
	d := obj(obj(readObject(a.state("artifact-curation.json"))["decisions"])[key])
	if !eligible(row, d) || d["curated_at"] == nil || d["source"] != "curator" || d["model"] == nil {
		t.Fatalf("%v %v", report, d)
	}
	if got := a.curate(t.Context(), true, 1); integer(got["titled"]) != 1 {
		t.Error(got)
	}
	if attempt(func() { checkedTitle(Object{"session_id": s.sid, "title": "Word"}, s.sid) }) == nil {
		t.Error("accepted one-word title")
	}
}

func TestPythonOwnedServer(t *testing.T) {
	// Use a dedicated test process and session, never a workstation server.
	if os.Getenv("GOCHUJANG_TEST_SERVER_CHILD") == "yes" {
		time.Sleep(45 * time.Second)
		return
	}
	a := fixture(t)
	port := str(a.section("server")["port"])
	cmd := exec.Command(must(os.Executable()), "-test.run=^TestPythonOwnedServer$", "--", "--port", port)
	cmd.Args[0] = "llama-server"
	cmd.Env = append(os.Environ(), "GOCHUJANG_TEST_SERVER_CHILD=yes")
	cmd.SysProcAttr = &syscall.SysProcAttr{Setsid: true}
	check(cmd.Start())
	defer func() { _ = cmd.Process.Kill(); _ = cmd.Wait() }()
	pid := cmd.Process.Pid
	ticks, _ := procInfo(pid)
	rec := Object{"owned": true, "pid": pid, "port": integer(port), "start_ticks": ticks, "argv": cmd.Args, "provenance": Object{"argv_hash": digest(cmd.Args)}}
	save(a.state("server/server.json"), rec)
	if !a.owned(a.serverRecord()) {
		t.Fatal("did not recognize Python server record")
	}
	for key, value := range (Object{"owned": false, "start_ticks": ticks + 1, "port": integer(port) + 1, "argv": []string{"llama-server", "--port", "1"}}) {
		save(a.state("server/server.json"), plus(rec, Object{key: value}))
		if yes(a.stopServer(true)["stopped"]) || !a.owned(obj(decode(encode(rec)))) {
			t.Fatalf("signalled unrelated process on %s mismatch", key)
		}
	}
	save(a.state("server/server.json"), rec)
	if !yes(a.stopServer(true)["stopped"]) || exists(a.state("server/server.json")) {
		t.Fatal("owned server cleanup failed")
	}
}

func TestSearchProvenanceAndCacheIsolation(t *testing.T) {
	a := fixture(t)
	s := toolSession(t, a, "free")
	var hits syncatomic.Int32
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		hits.Add(1)
		if r.URL.Path != "/search" || r.URL.Query().Get("q") != "low tide" {
			t.Error(r.URL)
		}
		w.Header().Set("Content-Type", "application/json")
		fmt.Fprint(w, `{"results":[{"url":"http://127.0.0.1/secret"},{"url":"https://example.org/tides","title":"Some   tides","content":"ebb","engines":["alpha","beta"]}],"answers":["ebb"]}`)
	}))
	defer server.Close()
	a.section("web")["searxng"] = server.URL
	for range 2 {
		res := invoke(t, s, "web_search", Object{"q": "low tide"})
		if res["content_is_untrusted_data"] != true || obj(res["features"])["result_count"] != 1 || !strings.Contains(str(res["content"]), "Some tides") || res["content_sha256"] == nil || strings.Contains(encode(res), server.URL) {
			t.Fatal(res)
		}
		row := a.one("SELECT * FROM observation_sources WHERE observation_id=?", res["observation_id"])
		if row["engine"] != "alpha,beta" || row["url"] != "https://example.org/tides" {
			t.Error(row)
		}
	}
	for key := range s.net.cache {
		raw := strings.TrimPrefix(key, "search:")
		rejected(t, s, "web_fetch", Object{"url": raw})
	}
	if hits.Load() != 1 {
		t.Fatalf("search made %d network calls", hits.Load())
	}
}

// Regression from 0c00116. In JSON, the escaped newline after D2F
// must not be interpreted as a fourth character of a credential.
func TestParserTokenDiagnostic(t *testing.T) {
	for v, want := range map[string]bool{
		"?? token: D2F\nbar 1: MISMATCH\n": false,
		"token=AbCd1234":                   true,
		"access_token=AbCd":                true,
		"https://example.org/?token=abc":   true,
		`{"token":"AbCd1234"}`:             true,
	} {
		if got := sensitive(encode(Object{"value": v})); got != want {
			t.Errorf("%q: got %t, want %t", v, got, want)
		}
	}
}
