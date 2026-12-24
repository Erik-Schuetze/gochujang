// Gochujang runs a local research harness, a read-only Observatory and a
// snapshot publisher. All three commands share the same record format.
package main

import (
	"bytes"
	"crypto/rand"
	"crypto/sha256"
	"embed"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"maps"
	"math"
	"os"
	"path/filepath"
	"slices"
	"strconv"
	"strings"
	"syscall"
	"time"
	"unicode/utf8"

	"github.com/pelletier/go-toml/v2"
)

//go:embed assets/* docs/openapi.json config/PROHIBITED.md config/prompts/*
var files embed.FS

// Object represents an open-ended JSON document or a SQLite row.
type Object = map[string]any

func str(v any) string {
	if v == nil {
		return ""
	}
	return fmt.Sprint(v)
}
func obj(v any) Object { m, _ := v.(Object); return m }
func list(v any) []any { a, _ := v.([]any); return a }
func number(v any) float64 {
	f, _ := strconv.ParseFloat(str(v), 64)
	if math.IsNaN(f) || math.IsInf(f, 0) {
		return 0
	}
	return f
}
func integer(v any) int { return int(number(v)) }
func yes(v any) bool    { b, _ := strconv.ParseBool(str(v)); return b }
func first(values ...string) string {
	for _, v := range values {
		if v != "" {
			return v
		}
	}
	return ""
}
func contains(s, words string) bool { return slices.Contains(strings.Fields(words), s) }
func fields(m Object, keys string) Object {
	out := Object{}
	for _, k := range strings.Fields(keys) {
		if v, ok := m[k]; ok {
			out[k] = v
		}
	}
	return out
}
func plus(a, b Object) Object {
	c := maps.Clone(a)
	if c == nil {
		c = Object{}
	}
	maps.Copy(c, b)
	return c
}
func add(m Object, k string, n int) { m[k] = integer(m[k]) + n }
func clip(s string, maxBytes int) string {
	if len(s) <= maxBytes {
		return s
	}
	n := max(0, maxBytes)
	for n > 0 && !utf8.RuneStart(s[n]) {
		n--
	}
	return s[:n]
}
func now() string             { return time.Now().UTC().Format("2006-01-02T15:04:05.000000+00:00") }
func id(prefix string) string { var b [8]byte; rand.Read(b[:]); return fmt.Sprintf("%s-%x", prefix, b) }
func hash(data []byte) string { return fmt.Sprintf("%x", sha256.Sum256(data)) }
func digest(v any) string     { return hash([]byte(encode(v))) }
func encode(v any) string {
	var b bytes.Buffer
	enc := json.NewEncoder(&b)
	enc.SetEscapeHTML(false)
	check(enc.Encode(v))
	return strings.TrimSuffix(b.String(), "\n")
}
func decode(s string) any {
	var v any
	if json.Unmarshal([]byte(s), &v) != nil {
		return nil
	}
	return v
}
func asset(name string) any { return decode(string(must(files.ReadFile("assets/" + name + ".json")))) }
func printJSON(v any)       { fmt.Println(string(must(json.MarshalIndent(v, "", "  ")))) }

// Unwind a failed operation to its nearest command, HTTP request or tool
// boundary. Only expected failures are recovered. Deferred rollbacks and
// descriptor cleanup run before the caller handles the error.
type failure struct{ error }

func check(err error) {
	if err != nil {
		panic(failure{err})
	}
}
func must[T any](v T, err error) T { check(err); return v }
func require(ok bool, msg string, args ...any) {
	if !ok {
		check(fmt.Errorf(msg, args...))
	}
}
func attempt(fn func()) (err error) {
	defer func() {
		if p := recover(); p != nil {
			if f, ok := p.(failure); ok {
				err = f.error
			} else {
				panic(p)
			}
		}
	}()
	fn()
	return nil
}

func expand(s string) string {
	if strings.HasPrefix(s, "~/") {
		return filepath.Join(must(os.UserHomeDir()), s[2:])
	}
	return s
}
func exists(p string) bool { _, err := os.Lstat(p); return err == nil }
func dir(p string) {
	check(os.MkdirAll(p, 0700))
	require(must(os.Lstat(p)).IsDir(), "unsafe directory %s", p)
}
func readLimit(r io.Reader, n int) []byte {
	b := must(io.ReadAll(io.LimitReader(r, int64(n)+1)))
	require(len(b) <= n, "input exceeds %d bytes", n)
	return b
}
func regular(f *os.File) os.FileInfo {
	info := must(f.Stat())
	require(info.Mode().IsRegular(), "regular file required")
	return info
}
func safeRead(p string, n int) []byte {
	f := must(os.OpenFile(p, os.O_RDONLY|syscall.O_NOFOLLOW|syscall.O_NONBLOCK, 0))
	defer f.Close()
	regular(f)
	return readLimit(f, n)
}
func readObject(p string) Object {
	if !exists(p) {
		return Object{}
	}
	var v Object
	check(json.Unmarshal(safeRead(p, 16<<20), &v))
	require(v != nil, "invalid document")
	return v
}
func atomic(p string, b []byte) {
	dir(filepath.Dir(p))
	if f, err := os.Lstat(p); err == nil {
		require(f.Mode().IsRegular(), "unsafe target %s", p)
	} else if !errors.Is(err, os.ErrNotExist) {
		check(err)
	}
	f := must(os.CreateTemp(filepath.Dir(p), ".write-*"))
	defer os.Remove(f.Name())
	defer f.Close()
	_, err := f.Write(b)
	check(err)
	check(f.Sync())
	check(f.Close())
	check(os.Rename(f.Name(), p))
}
func save(p string, v any) { atomic(p, []byte(encode(v))) }
func lock(p string) func() {
	dir(filepath.Dir(p))
	f := must(os.OpenFile(p, os.O_CREATE|os.O_RDWR|syscall.O_NOFOLLOW, 0600))
	if err := syscall.Flock(int(f.Fd()), syscall.LOCK_EX|syscall.LOCK_NB); err != nil {
		f.Close()
		check(fmt.Errorf("busy %s: %w", filepath.Base(p), err))
	}
	return func() { f.Close() }
}

type app struct {
	root              string
	config, overrides Object
	*store
}

func (a *app) path(s string) string       { return filepath.Join(a.root, s) }
func (a *app) state(s string) string      { return a.path(filepath.Join("state", s)) }
func (a *app) section(name string) Object { return obj(a.config[name]) }
func (a *app) setup() {
	for _, s := range strings.Fields("lab state state/locks state/logs state/experiments state/backups state/artifact-store state/artifact-store/blobs state/server") {
		dir(a.path(s))
	}
	check(os.Chmod(a.state(""), 0700))
	if a.section("workspace")["scaffold"] != false {
		for _, d := range strings.Fields("notes theories experiments artifacts in out skills portfolio") {
			dir(a.path("lab/" + d))
		}
	}
	a.store = openStore(a.state("gochujang.db"), "rw")
	a.migrate()
}
func (a *app) stopped() string {
	if exists(a.state("STOP")) {
		return "stopped"
	}
	if exists(a.state("PAUSE")) {
		return "paused"
	}
	return ""
}
func load(root string) *app {
	root = must(filepath.Abs(expand(first(root, os.Getenv("GOCHUJANG_ROOT"), "."))))
	a := &app{root: root, config: obj(asset("defaults")), overrides: Object{}}
	for _, name := range []string{"gochujang", "local"} {
		p := a.path("config/" + name + ".toml")
		if !exists(p) {
			continue
		}
		var data Object
		check(toml.Unmarshal(safeRead(p, 2<<20), &data))
		for k, v := range data {
			if a.config[k] != nil {
				require(obj(v) != nil, "expected table for %s", k)
				a.config[k] = plus(a.section(k), obj(v))
			} else {
				a.config[k] = v
			}
		}
		if name == "local" {
			a.overrides = data
		}
	}
	for k, v := range obj(asset("bounds")) {
		group := strings.ToLower(strings.Split(k, "_")[1])
		if group == "budget" {
			group = "budgets"
		}
		sec := a.section(group)
		for key, b := range obj(v) {
			bounds := list(b)
			n := max(number(bounds[0]), min(number(bounds[1]), number(sec[key])))
			if strings.HasSuffix(k, "INTS") {
				sec[key] = int(n)
			} else {
				sec[key] = n
			}
		}
	}
	for _, k := range strings.Fields("cpus tasks fsize_mib dir_mib memory_mib wall_s wall_hard_s output_bytes") {
		require(integer(a.section("sandbox")[k]) > 0, "invalid sandbox.%s", k)
	}
	return a
}
