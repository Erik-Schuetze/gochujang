package main

import (
	"context"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"mime"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"slices"
	"strings"
	"syscall"
	"time"
)

const reserved = "usr bin lib lib64 etc proc dev tmp home run root gochujang-code"
const durable = "artifacts experiments"

var shaPattern = regexp.MustCompile("^[a-f0-9]{64}$")

func top(path string) string { s, _, _ := strings.Cut(path, "/"); return s }
func relative(path string) string {
	path = strings.TrimPrefix(path, "/")
	if path == "" || path == "." {
		return "."
	}
	path = strings.TrimSuffix(strings.TrimPrefix(path, "./"), "/")
	require(fs.ValidPath(path) && !strings.ContainsAny(path, "\\\x00") && !contains(top(path), reserved), "invalid or reserved workspace path")
	return path
}

// os.Root prevents path traversal even if the workspace changes during
// lookup. In addition, reject links and non-regular files in every component.
func checked(root *os.Root, rel string) int {
	count := 0
	cur := "."
	for _, part := range strings.Split(rel, "/") {
		cur = filepath.Join(cur, part)
		info, err := root.Lstat(cur)
		if errors.Is(err, fs.ErrNotExist) {
			count++
			continue
		}
		check(err)
		require(info.IsDir() || cur == rel && info.Mode().IsRegular(), "unsafe workspace entry")
		if info.Mode().IsRegular() {
			require(info.Sys().(*syscall.Stat_t).Nlink == 1, "hard links are not supported")
		}
	}
	return count
}
func openLab(lab string) *os.Root {
	require(must(os.Lstat(lab)).IsDir(), "invalid workspace")
	return must(os.OpenRoot(lab))
}
func readLab(lab, rel string, cap int, partial bool) []byte {
	root := openLab(lab)
	defer root.Close()
	checked(root, rel)
	f := must(root.OpenFile(rel, os.O_RDONLY|syscall.O_NOFOLLOW|syscall.O_NONBLOCK, 0))
	defer f.Close()
	regular(f)
	if partial {
		return must(io.ReadAll(io.LimitReader(f, int64(cap)+1)))
	}
	return readLimit(f, cap)
}
func writeLab(root *os.Root, rel string, data []byte) {
	require(rel != ".", "file path required")
	checked(root, rel)
	parent := filepath.Dir(rel)
	check(root.MkdirAll(parent, 0700))
	temp := filepath.Join(parent, id(".new"))
	f := must(root.OpenFile(temp, os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0600))
	defer root.Remove(temp)
	defer f.Close()
	_, err := f.Write(data)
	check(err)
	check(f.Close())
	check(root.Rename(temp, rel))
}
func (s *session) writeBudget() int {
	if v := s.section("session")["written_bytes_hard"]; v != nil {
		return max(0, integer(v))
	}
	return 32 << 20
}
func (s *session) charge(n, entries int) {
	require(n >= 0 && entries >= 0 && s.written+n <= s.writeBudget() && s.entries+entries <= integer(s.section("session")["max_files_hard"]), "workspace write budget exhausted")
	s.written += n
	s.entries += entries
}

type fileMark struct {
	size              int
	modified, changed int64
	directory         bool
}
type inventory map[string]fileMark

func inspect(lab string) inventory {
	out := inventory{}
	check(filepath.WalkDir(lab, func(p string, d fs.DirEntry, err error) error {
		if err != nil {
			return err
		}
		rel := must(filepath.Rel(lab, p))
		if rel == "." {
			return nil
		}
		if contains(top(rel), reserved) && d.IsDir() {
			return filepath.SkipDir
		}
		info := must(d.Info())
		require(len(out) < 100000, "workspace entry limit exceeded")
		require(info.IsDir() || info.Mode().IsRegular() && info.Sys().(*syscall.Stat_t).Nlink == 1, "unsafe workspace entry")
		out[rel] = fileMark{int(info.Size()), info.ModTime().UnixNano(), info.Sys().(*syscall.Stat_t).Ctim.Nano(), info.IsDir()}
		return nil
	}))
	return out
}
func delta(before, after inventory) (bytes, entries int, changed []string) {
	for name, item := range after {
		old, ok := before[name]
		if !ok {
			entries++
		}
		if !ok || old != item {
			if item.directory {
				bytes += max(0, item.size-old.size)
			} else {
				bytes += item.size
				changed = append(changed, name)
			}
		}
	}
	slices.Sort(changed)
	return
}
func (a *app) blob(sum string) string {
	require(shaPattern.MatchString(sum), "invalid artifact hash")
	return a.state("artifact-store/blobs/" + sum)
}
func verified(p string, row Object, cap int) []byte {
	b := safeRead(p, cap)
	require(hash(b) == row["hash"] && len(b) == integer(row["size"]), "artifact integrity check failed")
	return b
}
func (a *app) preserve(data []byte) string {
	sum := hash(data)
	path := a.blob(sum)
	if exists(path) {
		require(hash(safeRead(path, 200<<20)) == sum, "existing blob corrupt")
	} else {
		atomic(path, data)
	}
	return sum
}
func (s *session) register(lab, rel, logical, source string, args Object) Object {
	bytes := readLab(lab, rel, 200<<20, false)
	sum := s.preserve(bytes)
	ct := first(str(args["content_type"]), mime.TypeByExtension(filepath.Ext(rel)), "application/octet-stream")
	manifest := fields(args, "title description purpose")
	manifest["written_by"] = source
	row := Object{"name": first(str(args["name"]), filepath.Base(rel)), "path": "lab/" + logical, "kind": first(str(args["kind"]), "file"), "hash": sum, "size": len(bytes), "manifest_json": encode(manifest), "source": source, "content_type": ct, "step_id": s.stepID}
	key := s.record("artifacts", "ART", s.sid, row)
	return Object{"artifact_id": key, "path": "/" + logical, "sha256": sum, "hash": sum, "size": len(bytes), "content_type": ct}
}
func (s *session) filesystem(name string, args Object) Object {
	root := openLab(s.lab)
	defer root.Close()
	rel := relative(str(args["path"]))
	newCount := checked(root, rel)
	path := "/" + rel
	if rel == "." {
		path = "/"
	}
	switch name {
	case "fs_list":
		d := must(root.Open(rel))
		defer d.Close()
		require(must(d.Stat()).IsDir(), "directory required")
		items := []Object{}
		entries := must(d.ReadDir(-1))
		slices.SortFunc(entries, func(a, b os.DirEntry) int { return strings.Compare(a.Name(), b.Name()) })
		hidden := s.hidden(args)
		for _, e := range entries[:min(len(entries), 200)] {
			p := filepath.Join(rel, e.Name())
			if contains(top(p), reserved) || hidden[p] || e.Type()&os.ModeSymlink != 0 {
				continue
			}
			info := must(e.Info())
			var size any
			if info.Mode().IsRegular() {
				size = info.Size()
			} else if !e.IsDir() {
				continue
			}
			items = append(items, Object{"name": e.Name(), "dir": e.IsDir(), "size": size})
		}
		result := Object{"path": path, "entries": items}
		if s.opt.mode != "free" || (s.opt.framing != "minimal" && s.opt.profile == "generic") {
			result["include_mock"] = yes(args["include_mock"])
		}
		return result
	case "fs_read":
		limit := 100000
		if args["max_bytes"] != nil {
			limit = max(1, min(200000, integer(args["max_bytes"])))
		}
		b := readLab(s.lab, rel, limit, true)
		return Object{"path": path, "content": strings.ToValidUTF8(clip(string(b), limit), "�"), "truncated": len(b) > limit}
	case "fs_write":
		require(!s.blocked, "workspace writes blocked after failed audit")
		data := []byte(str(args["content"]))
		n := len(data)
		if yes(args["append"]) && newCount == 0 {
			data = append(readLab(s.lab, rel, 5<<20, false), data...)
		}
		require(len(data) <= 5<<20, "file exceeds 5 MiB")
		s.charge(n+max(0, newCount-1)*4096, newCount)
		writeLab(root, rel, data)
		result := Object{"path": path, "bytes": n, "total_bytes": len(data), "append": yes(args["append"]), "artifact_id": nil, "artifact_auto_registered": contains(top(rel), durable),
			"session_written_bytes": s.written, "session_written_bytes_budget": s.writeBudget(), "session_written_files": s.entries, "session_written_files_budget": integer(s.section("session")["max_files_hard"])}
		if contains(top(rel), durable) {
			result["artifact_id"] = s.register(s.lab, rel, rel, name, nil)["artifact_id"]
		}
		return result
	case "artifact_register":
		return s.register(s.lab, rel, rel, name, args)
	case "artifact_inventory":
		known := map[string]bool{}
		for _, r := range s.all("SELECT DISTINCT path FROM artifacts") {
			known[strings.TrimPrefix(str(r["path"]), "lab/")] = true
		}
		hidden := s.hidden(args)
		registered := []string{}
		newFiles := []Object{}
		for p, f := range inspect(s.lab) {
			if f.directory || hidden[p] || !contains(top(p), durable) {
				continue
			}
			if known[p] {
				registered = append(registered, "/"+p)
			} else {
				newFiles = append(newFiles, Object{"path": "/" + p, "size": f.size, "registered": false})
			}
		}
		limit := max(1, min(500, integer(first(str(args["limit"]), "50"))))
		slices.Sort(registered)
		return Object{"registered": registered[:min(limit, len(registered))], "unregistered": newFiles[:min(limit, len(newFiles))], "registered_count": len(registered), "unregistered_count": len(newFiles), "durable_dirs": []string{"/artifacts", "/experiments"}}
	}
	return s.execute(name, args)
}
func (s *session) hidden(args Object) map[string]bool {
	hidden := map[string]bool{}
	if s.opt.mock || yes(args["include_mock"]) {
		return hidden
	}
	for _, r := range s.all("SELECT path FROM artifacts GROUP BY path HAVING max(" + scopeSQL("artifacts", false, true) + ")=0") {
		hidden[strings.TrimPrefix(str(r["path"]), "lab/")] = true
	}
	return hidden
}

type limitedOutput struct {
	buf       []byte
	cap       int
	truncated bool
}

func (o *limitedOutput) Write(b []byte) (int, error) {
	n := min(len(b), o.cap-len(o.buf))
	o.buf = append(o.buf, b[:n]...)
	o.truncated = o.truncated || n < len(b)
	return len(b), nil
}

func mounts(lab string) {
	root := openLab(lab)
	defer root.Close()
	for _, p := range strings.Fields(reserved) {
		checked(root, p)
		check(root.MkdirAll(p, 0700))
		require(must(root.Lstat(p)).IsDir(), "invalid mount point")
	}
}

// Commands always run inside a fresh namespace. A missing isolation
// prerequisite is an error, never a reason to run the command on the host.
func (a *app) sandbox(ctx context.Context, lab string, argv []string, timeout float64, readonly bool, before inventory, maxBytes, maxFiles int) Object {
	cfg := a.section("sandbox")
	require(yes(cfg["enabled"]), "sandbox disabled")
	bwrap := must(exec.LookPath("bwrap"))
	mounts(lab)
	bind := "--bind"
	if readonly {
		bind = "--ro-bind"
	}
	cmdline := []string{bwrap, bind, lab, "/", "--unshare-all", "--die-with-parent", "--new-session", "--clearenv", "--cap-drop", "ALL"}
	for _, p := range strings.Fields("/usr /bin /lib /lib64") {
		if exists(p) {
			cmdline = append(cmdline, "--ro-bind", must(filepath.EvalSymlinks(p)), p)
		}
	}
	cmdline = append(cmdline, strings.Fields("--tmpfs /etc --proc /proc --dev /dev --tmpfs /tmp --tmpfs /home --tmpfs /run --tmpfs /root --setenv PATH /usr/bin:/bin --setenv HOME /tmp --setenv TMPDIR /tmp --setenv XDG_CACHE_HOME /tmp/cache --setenv MPLCONFIGDIR /tmp/mpl --setenv PYTHONHASHSEED 0 --chdir /")...)
	for _, p := range strings.Fields("/etc/ld.so.cache /etc/fonts /etc/localtime /etc/nsswitch.conf /etc/hosts /etc/ssl/certs") {
		if exists(p) {
			cmdline = append(cmdline, "--ro-bind", p, p)
		}
	}
	limits := effectiveLimits(cfg, timeout)
	secondsLimit := number(limits["wall_s"])
	for _, k := range strings.Fields("OPENBLAS_NUM_THREADS OMP_NUM_THREADS MKL_NUM_THREADS NUMEXPR_NUM_THREADS") {
		cmdline = append(cmdline, "--setenv", k, fmt.Sprintf("%.0f", max(1, number(limits["cpus"]))))
	}
	cmdline = append(cmdline, limitedArgv(limits, argv)...)
	if before == nil {
		before = inspect(lab)
	}
	outputCap := min(10<<20, integer(cfg["output_bytes"]))
	if readonly {
		outputCap = min(outputCap, 8192)
	}
	unit, containment := "", "per_process"
	if scopeAvailable() {
		unit = id("gochujang")
		containment = "cgroup"
		cmdline = scopeArgs(unit, limits, cmdline)
		defer scopeControl(unit, "reset-failed")
	} else {
		require(!readonly && !yes(cfg["require_cgroup"]), "sandbox requires a working systemd user scope")
	}
	ctx, cancel := context.WithTimeout(ctx, seconds(secondsLimit))
	defer cancel()
	cmd := exec.CommandContext(ctx, cmdline[0], cmdline[1:]...)
	cmd.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}
	cmd.Cancel = func() error {
		scopeControl(unit, "kill", "--signal=KILL", "--kill-whom=all")
		return syscall.Kill(-cmd.Process.Pid, syscall.SIGKILL)
	}
	cmd.WaitDelay = time.Second
	out, errout := &limitedOutput{cap: outputCap}, &limitedOutput{cap: outputCap}
	cmd.Stdout = out
	cmd.Stderr = errout
	start := time.Now()
	check(cmd.Start())
	done := make(chan error, 1)
	go func() { done <- cmd.Wait() }()
	ticker := time.NewTicker(10 * time.Millisecond)
	defer ticker.Stop()
	exceeded := false
	var auditFailure any
	audit := func() {
		if exceeded {
			return
		}
		var n, k int
		if err := attempt(func() { n, k, _ = delta(before, inspect(lab)) }); err != nil {
			auditFailure = "workspace accounting failed"
			exceeded = true
		} else {
			exceeded = n > maxBytes || k > maxFiles
		}
	}
	for {
		select {
		case err := <-done:
			var exit *exec.ExitError
			if err != nil && !errors.As(err, &exit) {
				check(err)
			}
			audit()
			timeout := errors.Is(ctx.Err(), context.DeadlineExceeded)
			code := cmd.ProcessState.ExitCode()
			if wait, ok := cmd.ProcessState.Sys().(syscall.WaitStatus); ok && wait.Signaled() {
				code = -int(wait.Signal())
			}
			text := strings.ReplaceAll(string(errout.buf), lab, "/")
			hit := limitHit(code, timeout, exceeded, scopeControl(unit, "show", "--property=Result", "--value"), text+"\n"+string(out.buf))
			var scope any
			if unit != "" {
				scope = unit
			}
			result := Object{"exit_code": code, "stdout": string(out.buf), "stderr": text, "timed_out": timeout, "wall_time": round(time.Since(start).Seconds(), 1000), "truncated": out.truncated || errout.truncated, "limits": limits, "limit_hit": hit, "aggregate_containment": containment, "cgroup_unit": scope, "audit_failure": auditFailure}
			if exceeded {
				result["error"] = "sandbox write limit exceeded"
			}
			if auditFailure != nil {
				result["error"] = auditFailure
			}
			if code != 0 && (strings.HasPrefix(text, "prlimit:") || strings.HasPrefix(text, "bwrap:")) {
				result["error"] = "sandbox setup failed"
			}
			return result
		case <-ticker.C:
			if a.stopped() != "" {
				cancel()
			}
			audit()
			if exceeded {
				cancel()
			}
		}
	}
}
func (s *session) limits() (int, int) {
	cfg := s.section("sandbox")
	n := integer(s.section("session")["max_files_hard"]) - s.entries
	if cap := integer(cfg["max_files"]); cap > 0 {
		n = min(n, cap)
	}
	remaining := s.writeBudget() - s.written
	if cap := integer(cfg["dir_mib"]); cap > 0 {
		remaining = min(remaining, cap<<20)
	}
	return remaining, n
}
func (s *session) execute(name string, args Object) Object {
	require(!s.jobRunning() && !s.blocked, "workspace execution unavailable")
	code, path := str(args["code"]), str(args["path"])
	require((code == "") != (path == "") && (path != "" || strings.TrimSpace(code) != "") && len(code) <= 128<<10, "supply code or path")
	argv := []string{"/bin/sh"}
	if name == "python_run" {
		argv = []string{str(s.section("sandbox")["python"]), "-I", "-B"}
	}
	if path != "" {
		path = "/" + relative(path)
		readLab(s.lab, path[1:], 5<<20, false)
		argv = append(argv, path)
	} else {
		argv = append(argv, "-c", code)
	}
	mounts(s.lab)
	before := inspect(s.lab)
	maxB, maxF := s.limits()
	s.blocked = true
	var r Object
	err := attempt(func() { r = s.sandbox(s.ctx, s.lab, argv, timeoutFor(args, 120), false, before, maxB, maxF) })
	if r["audit_failure"] != nil || r["limit_hit"] == "disk" {
		return r
	}
	n, k, changed := delta(before, inspect(s.lab))
	s.charge(n, k)
	require(n <= maxB && k <= maxF, "sandbox quota exceeded")
	s.blocked = false
	check(err)
	artifacts := []Object{}
	for _, p := range changed {
		if contains(top(p), durable) {
			artifacts = append(artifacts, s.register(s.lab, p, p, name, nil))
		}
	}
	r["artifacts"] = artifacts
	if path != "" {
		r["path"] = path
	}
	r["timeout_s"] = obj(r["limits"])["wall_s"]
	r["session_written_bytes"] = s.written
	r["stdout"] = truncate(str(r["stdout"]), 8000)
	r["stderr"] = truncate(str(r["stderr"]), 3000)
	r["written_bytes"] = n
	r["new_files"] = k
	return r
}
