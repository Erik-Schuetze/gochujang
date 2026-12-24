package main

import (
	"os"
	"slices"
	"strings"
	"testing"
)

func TestServerLaunchRecipe(t *testing.T) {
	a := fixture(t)
	c := a.section("server")
	c["binary"] = a.path("llama-server")
	check(os.WriteFile(str(c["binary"]), []byte("fixture"), 0700))
	c["model"] = a.path("part-00001-of-00002.gguf")
	c["model_size_bytes"] = []any{3, 4}
	c["draft_model"] = a.path("draft.gguf")
	c["draft_model_size_bytes"] = 5
	for file, content := range map[string]string{"part-00001-of-00002.gguf": "one", "part-00002-of-00002.gguf": "four", "draft.gguf": "draft"} {
		atomic(a.path(file), []byte(content))
	}
	argv := a.serverArgs()
	if !slices.Contains(argv, "--no-mmproj") {
		t.Fatal("missing projector guard")
	}
	for flag, want := range map[string]string{"--spec-type": "draft-mtp", "--n-cpu-moe": "24", "--cache-type-k": "f16", "--cache-type-v": "f16", "--reasoning-effort": "high", "--load-mode": "mmap", "--lazy-mode": "auto", "--spec-draft-n-max": "3", "--spec-draft-model": str(c["draft_model"])} {
		i := slices.Index(argv, flag)
		if i < 0 || i+1 >= len(argv) || argv[i+1] != want {
			t.Errorf("%s missing or incorrect", flag)
		}
	}
	for k, v := range map[string]any{"load_mode": "", "draft_model": "absent.gguf", "template": "absent.jinja", "model_size_bytes": []any{3, 5}} {
		old := c[k]
		c[k] = v
		if attempt(func() { a.serverArgs() }) == nil {
			t.Errorf("%s accepted", k)
		}
		c[k] = old
	}
	c["host"] = "192.0.2.1"
	if attempt(func() { a.endpoint() }) == nil {
		t.Error("remote model endpoint permitted")
	}
	if a.owned(Object{"owned": true, "pid": os.Getpid(), "start_ticks": 1}) {
		t.Error("incorrect server identity")
	}
}

func TestModelStreamAndFallback(t *testing.T) {
	for _, text := range []string{`<tool_call>{"name":"fs_read","arguments":{"path":"/note"}}</tool_call>`, `<tool_call><function=fs_read><parameter=path>/note</parameter></function></tool_call>`} {
		calls := textCalls(text)
		if len(calls) != 1 || calls[0].Name != "fs_read" || obj(decode(calls[0].Args))["path"] != "/note" {
			t.Fatal(calls)
		}
	}
	if attempt(func() { parseStream(strings.NewReader("data: {bad}\n\n"), func() {}) }) == nil {
		t.Fatal("malformed stream accepted")
	}
}
