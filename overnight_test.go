package main

import (
	"fmt"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	syncatomic "sync/atomic"
	"testing"
)

func TestOvernightControls(t *testing.T) {
	a := load(t.TempDir())
	t.Setenv("GOCHUJANG_NIGHT_MODE", "free")
	t.Setenv("GOCHUJANG_NIGHT_MAX_TURNS", "2")
	t.Setenv("GOCHUJANG_NIGHT_MAX_SESSIONS", "2")
	t.Setenv("GOCHUJANG_NIGHT_SLEEP_S", "0")
	t.Setenv("GOCHUJANG_PUBLISH_DISABLE_TRIGGER", "")
	if a.overnight(t.Context(), []string{"status"}) != 0 || exists(a.state("")) {
		t.Fatal("status wrote state")
	}
	for _, bad := range []string{"-1", "1.5", "86401", "NaN", "0x10"} {
		t.Setenv("GOCHUJANG_NIGHT_SLEEP_S", bad)
		if attempt(func() { nightConfig() }) == nil {
			t.Errorf("accepted sleep %s", bad)
		}
	}
	t.Setenv("GOCHUJANG_NIGHT_SLEEP_S", "0")
	release := lock(a.state("locks/session.lock"))
	if attempt(func() { a.nightStart(t.Context()) }) == nil {
		t.Fatal("overlapped active session")
	}
	a.nightStop(t.Context())
	if exists(a.state("STOP")) || exists(a.state("PAUSE")) {
		t.Fatal("stopped an unrelated session")
	}
	release()
	var calls syncatomic.Int32
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/health" || r.URL.Path == "/props" || r.URL.Path == "/v1/models" {
			fmt.Fprint(w, "{}")
			return
		}
		if r.URL.Path != "/v1/chat/completions" {
			t.Errorf("unexpected path %s", r.URL.Path)
		}
		calls.Add(1)
		fmt.Fprint(w, "data: "+encode(Object{"choices": []Object{{"delta": Object{"content": "done"}, "finish_reason": "stop"}}})+"\n\ndata: [DONE]\n\n")
	}))
	defer server.Close()
	u := must(url.Parse(server.URL))
	atomic(a.path("config/local.toml"), []byte("[server]\nattach=true\nport="+u.Port()+"\n[curation]\nenabled=false\n"))
	if a.overnight(t.Context(), []string{"foreground"}) != 0 || calls.Load() != 2 {
		t.Fatalf("ran %d times", calls.Load())
	}
	if os.Getenv("GOCHUJANG_PUBLISH_DISABLE_TRIGGER") != "1" || exists(a.state("overnight.pid")) || a.lockHeld("overnight") {
		t.Fatal("runner cleanup failed")
	}
	atomic(a.state("STOP"), []byte("stop"))
	if attempt(func() { a.nightStart(t.Context()) }) == nil {
		t.Fatal("ignored STOP")
	}
}
