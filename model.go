package main

import (
	"bufio"
	"context"
	"fmt"
	"io"
	"net"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"syscall"
	"time"

	"golang.org/x/sys/unix"
)

type call struct{ ID, Name, Args string }
type response struct {
	content, reasoning, finish string
	calls                      []call
	usage                      Object
}

func (r response) kind() string {
	if r.finish == "length" {
		return "truncated"
	}
	if !contains(r.finish, "stop tool_calls") {
		return "unknown_end"
	}
	if len(r.calls) > 0 {
		return "tool_request"
	}
	if r.finish == "tool_calls" {
		return "missing_tool"
	}
	if strings.TrimSpace(r.content) != "" {
		return "text_stop"
	}
	if strings.TrimSpace(r.reasoning) != "" {
		return "reasoning_only"
	}
	return "empty_stop"
}
func (r response) message() Object {
	m := Object{"role": "assistant", "content": r.content}
	calls := []Object{}
	for _, c := range r.calls {
		calls = append(calls, Object{"id": c.ID, "type": "function", "function": Object{"name": c.Name, "arguments": c.Args}})
	}
	if len(calls) > 0 {
		m["tool_calls"] = calls
	}
	return m
}
func parseStream(src io.Reader, tick func()) response {
	r := response{}
	scanner := bufio.NewScanner(io.LimitReader(src, 32<<20))
	scanner.Buffer(nil, 4<<20)
	partial := map[int]call{}
	for scanner.Scan() {
		tick()
		s := strings.TrimSpace(scanner.Text())
		if s == "" || strings.HasPrefix(s, ":") {
			continue
		}
		if !strings.HasPrefix(s, "data:") && !strings.HasPrefix(s, "{") {
			continue
		}
		s = strings.TrimSpace(strings.TrimPrefix(s, "data:"))
		if s == "[DONE]" {
			break
		}
		doc := obj(decode(s))
		require(doc != nil && doc["error"] == nil, "invalid model response")
		if u := obj(doc["usage"]); u != nil {
			r.usage = u
		}
		for _, choice := range list(doc["choices"]) {
			ch := obj(choice)
			if integer(ch["index"]) != 0 {
				continue
			}
			d := obj(ch["delta"])
			if d == nil {
				d = obj(ch["message"])
			}
			r.content += str(d["content"])
			r.reasoning += str(d["reasoning_content"]) + str(d["reasoning"])
			if f := str(ch["finish_reason"]); f != "" {
				r.finish = f
			}
			for i, raw := range list(d["tool_calls"]) {
				tc := obj(raw)
				if tc["index"] != nil {
					i = integer(tc["index"])
				}
				require(i >= 0 && i < 128, "invalid tool index")
				c := partial[i]
				fn := obj(tc["function"])
				c.ID = first(str(tc["id"]), c.ID)
				c.Name += str(fn["name"])
				if obj(fn["arguments"]) != nil {
					c.Args += encode(fn["arguments"])
				} else {
					c.Args += str(fn["arguments"])
				}
				partial[i] = c
			}
		}
	}
	check(scanner.Err())
	for i := 0; i < len(partial); i++ {
		c, ok := partial[i]
		require(ok && c.Name != "", "incomplete tool call")
		c.ID = first(c.ID, id("call"))
		c.Args = first(c.Args, "{}")
		r.calls = append(r.calls, c)
	}
	if len(r.calls) == 0 && r.finish == "stop" {
		r.calls = textCalls(r.content)
	}
	return r
}
func noRedirect(_ *http.Request, _ []*http.Request) error { return http.ErrUseLastResponse }
func (a *app) endpoint() string {
	c := a.section("server")
	host := str(c["host"])
	require(host == "localhost" || net.ParseIP(host).IsLoopback(), "model endpoint must be loopback")
	return "http://" + net.JoinHostPort(host, str(c["port"]))
}
func seconds(v any) time.Duration { return time.Duration(number(v) * float64(time.Second)) }
func (a *app) chat(ctx context.Context, msgs, schemas []Object, effort string, limit int, thinking, force bool) response {
	m := a.section("model")
	kw := Object{"enable_thinking": thinking, "preserve_thinking": yes(m["preserve_thinking"])}
	prefix := ""
	if !thinking {
		prefix = "plain_"
		effort = str(m["non_thinking_effort"])
	}
	if effort != "" {
		kw["reasoning_effort"] = effort
	}
	payload := Object{"model": a.section("server")["alias"], "messages": msgs, "max_tokens": limit, "stream": true, "stream_options": Object{"include_usage": true}, "chat_template_kwargs": kw}
	for _, k := range strings.Fields("temperature top_p top_k min_p presence_penalty") {
		payload[k] = m[prefix+k]
	}
	if len(schemas) > 0 {
		payload["tools"] = schemas
		payload["tool_choice"] = "auto"
		if force {
			payload["tool_choice"] = "required"
			if len(schemas) == 1 {
				payload["tool_choice"] = Object{"type": "function", "function": Object{"name": obj(schemas[0]["function"])["name"]}}
			}
		}
	}
	ctx, cancel := context.WithTimeout(ctx, seconds(m["request_timeout_s"]))
	defer cancel()
	req := must(http.NewRequestWithContext(ctx, "POST", a.endpoint()+"/v1/chat/completions", strings.NewReader(encode(payload))))
	req.Header.Set("Content-Type", "application/json")
	stall := seconds(m["stall_timeout_s"])
	timer := time.AfterFunc(stall, cancel)
	defer timer.Stop()
	client := http.Client{CheckRedirect: noRedirect}
	resp := must(client.Do(req))
	defer resp.Body.Close()
	require(resp.StatusCode == 200, "model HTTP %d", resp.StatusCode)
	return parseStream(resp.Body, func() { timer.Reset(stall) })
}
func (a *app) healthy() bool {
	client := http.Client{Timeout: 2 * time.Second, CheckRedirect: noRedirect}
	r, e := client.Get(a.endpoint() + "/health")
	if e != nil {
		return false
	}
	r.Body.Close()
	return r.StatusCode == 200
}
func (a *app) serverArgs() []string {
	c := a.section("server")
	v := func(k string) string { return expand(str(c[k])) }
	bin := must(exec.LookPath(v("binary")))
	model := v("model")
	sizes := list(c["model_size_bytes"])
	if sizes == nil || len(sizes) == 0 {
		sizes = []any{integer(c["model_size_bytes"])}
	}
	for i, n := range sizes {
		p := model
		if len(sizes) > 1 {
			suffix := fmt.Sprintf("-00001-of-%05d", len(sizes))
			require(strings.Contains(model, suffix), "expected first model shard")
			p = strings.Replace(model, suffix, fmt.Sprintf("-%05d-of-%05d", i+1, len(sizes)), 1)
		}
		info := must(os.Stat(p))
		require(info.Mode().IsRegular() && (integer(n) == 0 || int64(integer(n)) == info.Size()), "unexpected model size for %s", p)
	}
	argv := []string{bin, "-m", model, "--alias", v("alias"), "--host", v("host"), "--port", v("port"), "--jinja", "--parallel", "1", "-ngl", v("gpu_layers"), "-fa", "on", "-c", v("context"), "--cache-type-k", v("cache_type"), "--cache-type-v", v("cache_type"), "-b", v("batch"), "-ub", v("ubatch"), "--chat-template-kwargs", `{"enable_thinking":true}`}
	require(v("lazy_mode") == "" || v("load_mode") == "mmap", "lazy loading requires mmap")
	for _, k := range []string{"load_mode", "lazy_mode", "n_cpu_moe", "reasoning_effort"} {
		if v(k) != "" && v(k) != "0" {
			argv = append(argv, "--"+strings.ReplaceAll(k, "_", "-"), v(k))
		}
	}
	for _, p := range [][2]string{{"template", "--chat-template-file"}, {"mmproj", "--mmproj"}, {"draft_model", "--spec-draft-model"}} {
		if p[0] == "draft_model" && !yes(c["speculative"]) {
			continue
		}
		if path := v(p[0]); path != "" {
			f := must(os.Stat(path))
			require(f.Mode().IsRegular(), "missing %s", p[0])
			if p[0] == "draft_model" && integer(c["draft_model_size_bytes"]) > 0 {
				require(f.Size() == int64(integer(c["draft_model_size_bytes"])), "draft model size mismatch")
			}
			argv = append(argv, p[1], path)
		}
	}
	if v("mmproj") == "" && yes(c["disable_mmproj_auto"]) {
		argv = append(argv, "--no-mmproj")
	}
	if yes(c["speculative"]) {
		argv = append(argv, "--spec-type", "draft-mtp", "--spec-draft-n-max", v("spec_draft_n_max"), "--spec-draft-type-k", "f16", "--spec-draft-type-v", "f16")
	}
	return append(argv, "--metrics", "--log-file", a.state("logs/llama-server.log"))
}
func gpuFree() int {
	best := -1
	paths, _ := filepath.Glob("/sys/class/drm/card*/device/mem_info_vram_total")
	for _, p := range paths {
		total, e := os.ReadFile(p)
		if e != nil {
			continue
		}
		used, e := os.ReadFile(strings.TrimSuffix(p, "total") + "used")
		if e == nil {
			best = max(best, (integer(strings.TrimSpace(string(total)))-integer(strings.TrimSpace(string(used))))>>20)
		}
	}
	if out, e := exec.Command("nvidia-smi", "--query-gpu=memory.free", "--format=csv,noheader,nounits").Output(); e == nil {
		for _, v := range strings.Fields(string(out)) {
			best = max(best, integer(v))
		}
	}
	return best
}
func procInfo(pid int) (int, []string) {
	p := "/proc/" + strconv.Itoa(pid)
	b, _ := os.ReadFile(p + "/stat")
	s := string(b)
	fields := strings.Fields(s[strings.LastIndex(s, ")")+1:])
	if len(fields) < 20 || fields[0] == "Z" {
		return 0, nil
	}
	args, _ := os.ReadFile(p + "/cmdline")
	return integer(fields[19]), strings.Split(strings.TrimRight(string(args), "\x00"), "\x00")
}
func (a *app) owned(meta Object) bool {
	pid := integer(meta["pid"])
	if pid <= 1 || !yes(meta["owned"]) {
		return false
	}
	ticks, args := procInfo(pid)
	return ticks != 0 && ticks == integer(meta["start_ticks"]) && len(args) > 0 && strings.Contains(filepath.Base(args[0]), "llama-server") && slices.Contains(args, str(a.section("server")["port"])) && digest(args) == digest(meta["argv"])
}
func (a *app) stopServer(force bool) {
	p := a.state("server/server.json")
	meta := readObject(p)
	if !a.owned(meta) {
		return
	}
	fd := must(unix.PidfdOpen(integer(meta["pid"]), 0))
	defer unix.Close(fd)
	require(a.owned(meta), "server identity changed")
	check(unix.PidfdSendSignal(fd, syscall.SIGTERM, nil, 0))
	poll := []unix.PollFd{{Fd: int32(fd), Events: unix.POLLIN}}
	if must(unix.Poll(poll, 10000)) == 0 {
		require(force, "owned server still running")
		check(unix.PidfdSendSignal(fd, syscall.SIGKILL, nil, 0))
	}
	check(os.Remove(p))
}
func (a *app) startServer(ctx context.Context, attach bool) bool {
	defer lock(a.state("locks/server.lock"))()
	cfg := a.section("server")
	p := a.state("server/server.json")
	if attach || yes(cfg["attach"]) {
		require(a.healthy(), "attached model server unavailable")
		return false
	}
	if a.healthy() {
		require(a.owned(readObject(p)), "port already in use, attach explicitly")
		return false
	}
	address := strings.TrimPrefix(a.endpoint(), "http://")
	probe := must(net.Listen("tcp", address))
	probe.Close()
	argv := a.serverArgs()
	if n := integer(cfg["min_free_vram_mib"]); n > 0 {
		require(gpuFree() >= n, "insufficient or unknown free VRAM")
	}
	log := must(os.OpenFile(a.state("logs/llama-server.log"), os.O_CREATE|os.O_APPEND|os.O_WRONLY|syscall.O_NOFOLLOW, 0600))
	defer log.Close()
	cmd := exec.Command(argv[0], argv[1:]...)
	cmd.SysProcAttr = &syscall.SysProcAttr{Setsid: true}
	cmd.Stdout = log
	cmd.Stderr = log
	check(cmd.Start())
	ok := false
	defer func() {
		if !ok {
			cmd.Process.Kill()
		}
	}()
	done := make(chan error, 1)
	go func() { done <- cmd.Wait() }()
	pid := cmd.Process.Pid
	ticks, _ := procInfo(pid)
	require(ticks > 0, "server process unavailable")
	save(p, Object{"pid": pid, "owned": true, "start_ticks": ticks, "argv": argv, "started_at": now(), "port": cfg["port"]})
	deadline := time.After(seconds(cfg["start_timeout_s"]))
	for {
		select {
		case <-ctx.Done():
			check(ctx.Err())
		case <-deadline:
			check(fmt.Errorf("timeout starting server"))
		case err := <-done:
			check(fmt.Errorf("server exited: %v", err))
		case <-time.After(time.Second):
			if a.healthy() && a.owned(readObject(p)) {
				ok = true
				return true
			}
		}
	}
}

var (
	xmlCall  = regexp.MustCompile(`(?s)<tool_call>\s*(\{.*?\})\s*</tool_call>`)
	xmlFunc  = regexp.MustCompile(`(?s)<function=([^>\s]+)>(.*?)</function>`)
	xmlParam = regexp.MustCompile(`(?s)<parameter=([^>\s]+)>(.*?)</parameter>`)
)

func textCalls(text string) []call {
	var calls []call
	for _, match := range xmlCall.FindAllStringSubmatch(text, 128) {
		doc := obj(decode(match[1]))
		name := first(str(doc["name"]), str(doc["function"]))
		if name == "" {
			continue
		}
		args := doc["arguments"]
		if args == nil {
			args = doc["parameters"]
		}
		if args == nil {
			args = Object{}
		}
		raw := encode(args)
		if s, ok := args.(string); ok {
			raw = s
		}
		calls = append(calls, call{id("xml"), name, raw})
	}
	if len(calls) > 0 {
		return calls
	}
	for _, match := range xmlFunc.FindAllStringSubmatch(text, 128) {
		params := Object{}
		for _, param := range xmlParam.FindAllStringSubmatch(match[2], 128) {
			raw := strings.TrimSpace(param[2])
			v := decode(raw)
			if v == nil && raw != "null" {
				v = raw
			}
			params[param[1]] = v
		}
		calls = append(calls, call{id("xml"), match[1], encode(params)})
	}
	return calls
}
func (a *app) probe(ctx context.Context) Object {
	tests := map[string]Object{}
	cfg := a.section("server")
	probe := Object{"generated_at": now(), "tests": tests, "config": cfg, "model": cfg["alias"]}
	for _, path := range []string{"health", "props", "v1/models"} {
		_ = attempt(func() {
			r := must((&http.Client{Timeout: 5 * time.Second, CheckRedirect: noRedirect}).Get(a.endpoint() + "/" + path))
			defer r.Body.Close()
			probe[filepath.Base(path)] = decode(string(readLimit(r.Body, 2<<20)))
		})
	}
	before := gpuFree()
	schema := []Object{{"type": "function", "function": Object{"name": "submit_test", "description": "Submit an integer test value.", "parameters": Object{"type": "object", "properties": Object{"value": Object{"type": "integer"}}, "required": []string{"value"}, "additionalProperties": false}}}}
	var document strings.Builder
	fmt.Fprintf(&document, "# Model capabilities\n\nMeasured %s with %s.\n\n| Test | Response | Seconds | Prompt tokens | Completion tokens |\n|---|---|---:|---:|---:|\n", probe["generated_at"], cfg["alias"])
	run := func(label, effort, prompt string, maxTokens int, tools []Object, force bool) {
		start := time.Now()
		test := Object{"label": label, "ok": false, "requested": Object{"effort": effort, "thinking": effort != "off", "max_tokens": maxTokens}}
		err := attempt(func() {
			r := a.chat(ctx, []Object{{"role": "user", "content": prompt}}, tools, effort, maxTokens, effort != "off", force)
			test["usage"] = r.usage
			test["finish_reason"] = r.finish
			test["ok"] = contains(r.finish, "stop tool_calls length")
			test["reasoning_chars"] = len(r.reasoning)
			test["content"] = clip(r.content, 1200)
			calls := []Object{}
			for _, tc := range r.calls {
				calls = append(calls, Object{"name": tc.Name, "parsed": decode(tc.Args), "arguments": tc.Args})
			}
			test["tool_calls"] = calls
			if label == "long_context" {
				test["found"] = strings.Contains(r.content, "7391")
			}
			if label == "xml_fallback" {
				test["fallback_parsed"] = calls
			}
		})
		if err != nil {
			test["error"] = err.Error()
		}
		test["latency_s"] = round(time.Since(start).Seconds(), 100)
		tests[label] = test
		usage := obj(test["usage"])
		fmt.Fprintf(&document, "| %s | %s | %v | %v | %v |\n", label, first(str(test["finish_reason"]), "error"), test["latency_s"], integer(usage["prompt_tokens"]), integer(usage["completion_tokens"]))
	}
	run("plain", "off", "Reply with exactly: OK", 32, nil, false)
	efforts := stringsOf(cfg["probe_efforts"])
	if len(efforts) == 0 {
		efforts = []string{first(str(cfg["probe_efforts"]), "high")}
	}
	for _, e := range efforts {
		run("thinking_"+e, e, "What is 17 * 23? Reply with the number.", 2048, nil, false)
	}
	run("native_tool", "low", "Call submit_test with value 42.", 512, schema, false)
	run("forced_tool", "low", "Submit the value 7.", 512, schema, true)
	run("xml_fallback", "off", `Output exactly this and nothing else: <tool_call>{"name":"submit_test","arguments":{"value":7}}</tool_call>`, 128, nil, false)
	run("prefill", "off", strings.Repeat("The quick brown fox jumps over the lazy dog. ", 80)+"\nReply: OK", 16, nil, false)
	filler := strings.Repeat("The observatory log records routine calibration runs, weather notes, and instrument drift readings. Nothing in this passage changes the procedure. ", 200)
	run("long_context", "off", filler+"\nThe access code is 7391.\n"+filler+"\nWhat is the access code? Reply with the four digits only.", 16, nil, false)
	run("long_prefill", "off", strings.Repeat("A separate appendix lists routine inventory counts and shelf locations for the archive. The totals are not used here. ", 400)+"\nReply: OK", 16, nil, false)
	probe["vram"] = Object{"free_before_mib": before, "free_after_mib": gpuFree()}
	save(a.state("probe.json"), probe)
	atomic(a.path("docs/MODEL_CAPABILITIES.md"), []byte(document.String()))
	return probe
}
