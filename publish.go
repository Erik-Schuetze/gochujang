package main

import (
	"bytes"
	"context"
	"crypto/rand"
	"crypto/sha256"
	"encoding/json"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"slices"
	"strings"
	"syscall"
	"time"

	"modernc.org/sqlite"
)

const publishedTables = "sessions steps observations observation_sources questions question_events theories predictions experiments experiment_runs episodes artifacts notes retrieval_log"

var generation = regexp.MustCompile("^g-[0-9]{10}-[a-f0-9]{16}$")
var sourceID = regexp.MustCompile("^src-[0-9a-f]{32}$")

func seal(core Object) Object {
	d := digest(core)
	return plus(core, Object{"manifest_sha256": d, "generation_id": fmt.Sprintf("g-%010d-%s", integer(core["sequence"]), d[:16])})
}
func backup(db *store, path string) {
	conn := must(db.db.Conn(context.Background()))
	defer conn.Close()
	check(conn.Raw(func(driver any) error {
		src, ok := driver.(interface {
			NewBackup(string) (*sqlite.Backup, error)
		})
		if !ok {
			return fmt.Errorf("backup unavailable")
		}
		b, err := src.NewBackup(path)
		if err != nil {
			return err
		}
		_, err = b.Step(-1)
		finish := b.Finish()
		if err != nil {
			return err
		}
		return finish
	}))
}
func fileHash(path string) string {
	f := must(os.OpenFile(path, os.O_RDONLY|syscall.O_NOFOLLOW|syscall.O_NONBLOCK, 0))
	defer f.Close()
	regular(f)
	h := sha256.New()
	_, err := io.Copy(h, f)
	check(err)
	return fmt.Sprintf("%x", h.Sum(nil))
}
func fileEntry(root, path string) Object {
	p := filepath.Join(root, path)
	return Object{"path": path, "sha256": fileHash(p), "size": must(os.Stat(p)).Size()}
}
func verifyFile(path string, entry Object) {
	require(fileHash(path) == entry["sha256"] && int(must(os.Stat(path)).Size()) == integer(entry["size"]), "pending file failed verification")
}
func scanFile(path string) {
	f := must(os.Open(path))
	defer f.Close()
	buf := make([]byte, 256<<10)
	overlap := ""
	for {
		n, e := f.Read(buf)
		if n > 0 {
			chunk := overlap + string(buf[:n])
			require(!sensitive(chunk), "sensitive data in snapshot")
			overlap = chunk[max(0, len(chunk)-8192):]
		}
		if e == io.EOF {
			break
		}
		check(e)
	}
}
func (a *app) recoverBlob(r Object) {
	p := a.blob(str(r["hash"]))
	if exists(p) {
		verified(p, r, 200<<20)
		return
	}
	rel := strings.TrimPrefix(str(r["path"]), "lab/")
	b := readLab(a.path("lab"), relative(rel), 200<<20, false)
	require(hash(b) == r["hash"] && len(b) == integer(r["size"]), "original bytes changed")
	a.preserve(b)
}

type withheldData struct {
	values  []string
	windows map[string]bool
}

func (w *withheldData) add(row Object, b []byte) {
	w.values = append(w.values, str(row["id"]), str(row["hash"]), str(row["path"]))
	if len(b) == 0 || bytes.IndexByte(b, 0) >= 0 {
		return
	}
	for i := 0; i+64 <= len(b); i += 32 {
		require(len(w.windows) < 500000, "too many withheld fingerprints")
		w.windows[string(b[i:i+64])] = true
	}
	if len(b) >= 5 && len(b) < 64 {
		w.values = append(w.values, string(b))
	}
}
func (w *withheldData) matches(text string) bool {
	if len(w.values) == 0 {
		return false
	}
	for _, v := range w.values {
		if v != "" && strings.Contains(text, v) {
			return true
		}
	}
	if len(w.windows) > 0 {
		for i := 0; i+64 <= len(text); i++ {
			if w.windows[text[i:i+64]] {
				return true
			}
		}
	}
	return false
}

// Only ship a schema whose application columns have an explicit scrub path.
// FTS5 maintains its own shadow tables. They are rebuilt before export.
func verifySchema(db *store) {
	expected := openStore(":memory:", "copy")
	defer expected.close()
	expected.migrate()
	const layout = `SELECT s.name, s.type, p.name AS col, p.type AS datatype
 FROM sqlite_schema AS s LEFT JOIN pragma_table_xinfo(s.name) AS p
 WHERE s.type IN ('table','view','trigger') AND s.name NOT LIKE 'sqlite_stat%'
 ORDER BY s.name, s.type, p.name`
	require(encode(db.all(layout)) == encode(expected.all(layout)), "unexpected snapshot schema")
}

func sanitizeCopy(tx *store, w *withheldData) {
	tx.exec("UPDATE sessions SET pid=NULL")
	for _, table := range strings.Fields(counted + " schema_migrations") {
		key := "id"
		if table == "schema_migrations" {
			key = "version"
		}
		for _, row := range tx.all("SELECT * FROM " + table) {
			for column, value := range row {
				_, binary := value.([]byte)
				require(!binary, "unexpected blob at %s.%s", table, column)
				raw, ok := value.(string)
				if !ok {
					continue
				}
				clean := raw
				switch {
				case table == "sessions" && strings.HasSuffix(column, "_json") || contains(column, "provenance_json context_json evidence_json detail_json result_json metrics_json artifacts_json manifest_json"):
					if raw != "" {
						require(json.Valid([]byte(raw)), "invalid JSON at %s.%s", table, column)
						clean = encode(scrub(decode(raw)))
					}
				case contains(column, "frozen_dir entrypoint path model_path stdout_path stderr_path"):
					if filepath.IsAbs(raw) || strings.Contains(raw, "..") || strings.Contains(raw, "~") {
						clean = filepath.Base(raw)
					}
				}
				if w.matches(clean) || w.matches(strings.ReplaceAll(clean, `\n`, "\n")) || len(w.values) > 0 && table == "steps" && column == "detail_json" && contains(str(row["kind"]), "fs_write artifact_register python_run shell_run experiment_run") {
					if strings.HasSuffix(column, "_json") {
						clean = `{"withheld":true}`
					} else if column != "id" {
						clean = "[withheld]"
					}
				}
				require(!sensitive(clean), "publication denied at %s.%s", table, column)
				if clean != raw {
					require(validColumn.MatchString(column), "unexpected schema")
					tx.exec("UPDATE "+table+" SET "+column+"=? WHERE "+key+"=?", clean, row[key])
				}
			}
		}
	}
	// Rebuild every search index from sanitized text. Old shadow pages can
	// otherwise retain deleted or withheld fragments in the exported file.
	for table, spec := range indexFields {
		tx.exec("DELETE FROM " + table + "_fts")
		tx.exec("INSERT INTO " + table + "_fts SELECT id," + strings.Join(strings.Fields(spec)[1:], ",") + " FROM " + table)
	}
}

var validColumn = regexp.MustCompile("^[a-zA-Z_][a-zA-Z0-9_]*$")

func (a *app) buildSnapshot(root, source string, sequence int) Object {
	require(sourceID.MatchString(source) && sequence > 0, "invalid source identity")
	dir(filepath.Join(root, "snapshot"))
	path := filepath.Join(root, "snapshot/gochujang.db")
	src := openStore(a.state("gochujang.db"), "ro")
	defer src.close()
	backup(src, path)
	db := openStore(path, "copy")
	defer db.close()
	require(integer(db.scalar("PRAGMA user_version")) == 2, "unsupported database")
	verifySchema(db)
	require(db.scalar("PRAGMA journal_mode=delete") == "delete", "cannot switch snapshot to rollback journal")
	decisions := obj(readObject(a.state("artifact-curation.json"))["decisions"])
	withheld := &withheldData{windows: map[string]bool{}}
	entries := []any{}
	total := 0
	hidden := 0
	for _, row := range db.all("SELECT * FROM artifacts ORDER BY id") {
		k, sum := str(row["id"]), str(row["hash"])
		var data []byte
		_ = attempt(func() {
			if !exists(a.blob(sum)) {
				a.recoverBlob(row)
			}
			data = verified(a.blob(sum), row, 200<<20)
		})
		if !eligible(row, obj(decisions[k])) || passive(row, data) == "" {
			hidden++
			withheld.add(row, data)
			db.exec("DELETE FROM artifacts WHERE id=?", k)
			continue
		}
		total += len(data)
		require(total <= 1<<30, "artifact budget exceeded")
		entry := fields(row, "id size kind name")
		entry["sha256"] = sum
		entry["recorded_path"] = row["path"]
		entries = append(entries, entry)
	}
	db.transaction(func(tx *store) { sanitizeCopy(tx, withheld) })
	db.exec("VACUUM")
	require(db.scalar("PRAGMA integrity_check") == "ok" && len(db.all("PRAGMA foreign_key_check")) == 0, "invalid snapshot")
	raw, research := fields(db.counts("", true, true), publishedTables), fields(db.counts("", false, false), publishedTables)
	var status Object
	_ = attempt(func() { status = readObject(a.state("status.json")) })
	if status["generated_at"] == nil || withheld.matches(encode(status)) {
		status = view{db, false, false}.status(nil, "")
	}
	status = obj(scrub(decode(encode(status))))
	if c := obj(status["counts"]); c != nil {
		c["artifacts"] = raw["artifacts"]
	}
	require(!sensitive(encode(status)) && !withheld.matches(encode(status)), "status failed privacy check")
	save(filepath.Join(root, "status/status.json"), status)
	db.close()
	scanFile(path)
	snapshot := plus(fileEntry(root, "snapshot/gochujang.db"), Object{"integrity": "ok", "journal_mode": "delete"})
	ts := timestamp(status["generated_at"]).UTC().Format(time.RFC3339)
	stat := plus(fileEntry(root, "status/status.json"), Object{"state": first(str(status["state"]), "unknown"), "generated_at": ts, "stale_after_seconds": integer(first(str(a.section("api")["status_stale_seconds"]), "900"))})
	manifest := seal(Object{"source_id": source, "sequence": sequence, "source_version": "0.1.0", "format": "gochujang-research-snapshot", "format_version": 1, "protocol_version": 1, "schema_version": 2, "created_at": time.Now().UTC().Format(time.RFC3339), "snapshot": snapshot, "status": stat, "artifacts": entries, "counts": raw,
		"counts_scope": Object{"research": research, "excluded": exclusions(raw, research), "withheld_artifacts": hidden, "excludes": []string{"sessions.trigger=mock", "sessions.model_meta.kind=mock", "sessions.mode=synthetic", "observations.world=synthetic"}},
		"validation":   Object{"integrity": "ok", "foreign_keys": "ok", "foreign_key_tables": []string{"observation_sources", "question_events"}},
		"sanitization": Object{"version": 2, "rules": strings.Fields("drop-session-pid strip-model-host-port redact-absolute-paths sanitize-traversal-paths scan-all-database-text scan-manifest decode-percent-and-base64-secrets research-scoped-status")}})
	require(!sensitive(encode(manifest)), "manifest failed privacy check")
	save(filepath.Join(root, "manifest.json"), manifest)
	return manifest
}
func privateFile(path string) string {
	f := must(os.OpenFile(path, os.O_RDONLY|syscall.O_NONBLOCK|syscall.O_NOFOLLOW, 0))
	defer f.Close()
	require(regular(f).Mode().Perm() == 0600, "token file must be mode 0600")
	return strings.TrimSpace(string(readLimit(f, 64<<10)))
}
func envFile() string {
	return expand(first(os.Getenv("GOCHUJANG_PUBLISH_ENV_FILE"), "~/.config/gochujang/publish.env"))
}

type publisher struct {
	url, token, addr, tokenFile, trigger string
	timeout                              float64
	attempts                             int
	dry, status, force                   bool
	conflict                             func(string, int)
}

func (p *publisher) configure() {
	env := map[string]string{}
	if exists(envFile()) {
		for _, line := range strings.Split(privateFile(envFile()), "\n") {
			key, v, ok := strings.Cut(strings.TrimPrefix(strings.TrimSpace(line), "export "), "=")
			if ok {
				env[key] = strings.Trim(strings.TrimSpace(v), "\"'")
			}
		}
	}
	get := func(key string) string {
		return first(os.Getenv("GOCHUJANG_PUBLISH_"+key), env["GOCHUJANG_PUBLISH_"+key])
	}
	p.url = strings.TrimSuffix(first(p.url, get("URL"), "https://gochujang-ingest.erik-schuetze.dev/v1/ingest"), "/")
	p.addr = first(p.addr, get("CONNECT_ADDR"))
	p.token = first(p.token, get("TOKEN"), os.Getenv("GOCHUJANG_INGEST_TOKEN"), env["GOCHUJANG_INGEST_TOKEN"])
	if p.tokenFile != "" {
		p.token = privateFile(expand(p.tokenFile))
	}
	require(p.token != "" && !strings.ContainsAny(p.token, "\n\r"), "ingest token required")
	u := must(url.Parse(p.url))
	require(u.User == nil && u.RawQuery == "" && u.Fragment == "" && u.Hostname() != "" && (u.Scheme == "https" || u.Scheme == "http" && net.ParseIP(u.Hostname()).IsLoopback() && yes(os.Getenv("GOCHUJANG_PUBLISH_ALLOW_INSECURE_HTTP"))), "HTTPS ingest URL required")
	if p.attempts == 0 {
		p.attempts = integer(first(get("ATTEMPTS"), "6"))
	}
	if p.timeout == 0 {
		p.timeout = number(first(get("TIMEOUT_S"), "30"))
	}
	require(p.attempts > 0 && p.attempts <= 20 && p.timeout > 0 && p.timeout <= 600, "invalid retry settings")
}
func (p publisher) request(ctx context.Context, method, path, filename string, doc Object) Object {
	tr := &http.Transport{DisableKeepAlives: true}
	if p.addr != "" {
		tr.DialContext = func(ctx context.Context, network, addr string) (net.Conn, error) {
			return (&net.Dialer{}).DialContext(ctx, network, p.addr)
		}
	}
	client := http.Client{Timeout: seconds(p.timeout), Transport: tr, CheckRedirect: noRedirect}
	for i := 0; i < p.attempts; i++ {
		var reader io.Reader
		var f *os.File
		if doc != nil {
			reader = strings.NewReader(encode(doc))
		}
		if filename != "" {
			f = must(os.OpenFile(filename, os.O_RDONLY|syscall.O_NOFOLLOW|syscall.O_NONBLOCK, 0))
			reader = f
		}
		req := must(http.NewRequestWithContext(ctx, method, p.url+path, reader))
		req.Header.Set("Authorization", "Bearer "+p.token)
		req.Header.Set("Accept", "application/json")
		if f != nil {
			req.ContentLength = regular(f).Size()
			req.Header.Set("Content-Type", "application/octet-stream")
			req.Header.Set("X-Gochujang-Size", str(req.ContentLength))
		}
		if doc != nil || strings.HasSuffix(path, "/status") {
			req.Header.Set("Content-Type", "application/json")
		}
		resp, err := client.Do(req)
		if f != nil {
			f.Close()
		}
		if err == nil {
			data, e := io.ReadAll(io.LimitReader(resp.Body, 2<<20))
			resp.Body.Close()
			check(e)
			if resp.StatusCode >= 200 && resp.StatusCode < 300 {
				if len(data) == 0 {
					return Object{}
				}
				var out Object
				check(json.Unmarshal(data, &out))
				return out
			}
			if resp.StatusCode == http.StatusConflict && p.conflict != nil {
				errInfo := obj(decode(string(data)))
				code := str(errInfo["error"])
				if contains(code, "stale_generation sequence_conflict") {
					p.conflict(code, integer(errInfo["current_sequence"]))
					require(false, "ingest conflict: %s", code)
				}
			}
			require(resp.StatusCode >= 500 || resp.StatusCode == 429 || resp.StatusCode == 408, "ingest HTTP %d", resp.StatusCode)
		}
		if i+1 < p.attempts {
			select {
			case <-ctx.Done():
				check(ctx.Err())
			case <-time.After(time.Second << min(i, 4)):
			}
		}
	}
	require(false, "ingest unavailable after %d attempts", p.attempts)
	return nil
}
func abandonPending(root string, pending Object, reason string) {
	k := str(pending["generation_id"])
	require(generation.MatchString(k), "invalid pending generation")
	stage := filepath.Join(root, "pending", k)
	dir(filepath.Join(root, "abandoned"))
	target := filepath.Join(root, "abandoned", k+"-"+str(time.Now().UnixNano()))
	if exists(stage) {
		require(must(os.Lstat(stage)).IsDir(), "unsafe pending directory")
		check(os.Rename(stage, target))
	} else {
		dir(target)
	}
	save(filepath.Join(target, "reason.json"), Object{"reason": reason, "abandoned_at": now()})
	check(os.Rename(filepath.Join(root, "pending.json"), filepath.Join(target, "pending.json")))
}

func (a *app) publish(ctx context.Context, p publisher) Object {
	root := a.state("publish")
	statePath, pendingPath := filepath.Join(root, "state.json"), filepath.Join(root, "pending.json")
	if p.status {
		state := readObject(statePath)
		return plus(fields(state, "source_id sequence last_generation_id last_attempt last_result updated_at"), Object{"state": state, "pending": fields(readObject(pendingPath), "generation_id sequence created_at begun trigger"), "configured": exists(envFile()) || os.Getenv("GOCHUJANG_PUBLISH_TOKEN") != "" || os.Getenv("GOCHUJANG_INGEST_TOKEN") != ""})
	}
	if !p.dry {
		if p.tokenFile != "" && !filepath.IsAbs(expand(p.tokenFile)) {
			p.tokenFile = a.path(p.tokenFile)
		}
		p.configure()
	}
	dir(root)
	defer lock(filepath.Join(root, "publish.lock"))()
	state := readObject(statePath)
	pending := readObject(pendingPath)
	if !exists(statePath) {
		require(!exists(pendingPath), "missing state for pending generation")
		state = Object{"source_id": fmt.Sprintf("src-%x", randBytes(16)), "sequence": 0}
		if !p.dry {
			save(statePath, state)
		}
	}
	source := str(state["source_id"])
	last := integer(state["sequence"])
	require(sourceID.MatchString(source) && str(last) == str(state["sequence"]) && last >= 0 && last < 9999999999, "invalid source state")
	if !p.dry && exists(pendingPath) {
		require(generation.MatchString(str(pending["generation_id"])), "malformed pending generation")
		if p.force {
			abandonPending(root, pending, "forced fresh generation")
			pending = nil
		}
	}
	seq := last + 1
	if !p.dry && len(pending) > 0 {
		seq = integer(pending["sequence"])
		require(seq > 0 && (seq == last || seq == last+1), "pending sequence mismatch")
	}
	if p.dry || len(pending) == 0 {
		work := must(os.MkdirTemp(root, ".snapshot-"))
		defer os.RemoveAll(work)
		m := a.buildSnapshot(work, source, seq)
		pending = fields(m, "generation_id sequence manifest_sha256 source_id counts counts_scope")
		if p.dry {
			return plus(pending, Object{"ok": true, "dry_run": true, "state": "dry_run", "manifest": m})
		}
		dir(filepath.Join(root, "pending"))
		check(os.Rename(work, filepath.Join(root, "pending", str(m["generation_id"]))))
		pending["manifest"] = m
		pending["created_at"] = now()
		pending["trigger"] = p.trigger
		pending["begun"] = false
		save(pendingPath, pending)
	}
	k := str(pending["generation_id"])
	require(generation.MatchString(k), "invalid pending generation")
	work := filepath.Join(root, "pending", k)
	require(must(os.Lstat(work)).IsDir(), "unsafe staging directory")
	m := obj(pending["manifest"])
	if m == nil {
		m = readObject(filepath.Join(work, "manifest.json"))
	}
	core := plus(m, nil)
	delete(core, "generation_id")
	delete(core, "manifest_sha256")
	require(encode(seal(core)) == encode(m) && m["source_id"] == source && m["generation_id"] == k && integer(m["sequence"]) == seq && (pending["manifest_sha256"] == nil || pending["manifest_sha256"] == m["manifest_sha256"]), "pending manifest mismatch")
	require(!sensitive(encode(m)), "unsafe manifest")
	for _, part := range []string{"snapshot", "status"} {
		entry := obj(m[part])
		rel := str(entry["path"])
		require(rel == map[string]string{"snapshot": "snapshot/gochujang.db", "status": "status/status.json"}[part], "invalid pending path")
		path := filepath.Join(work, rel)
		verifyFile(path, entry)
		scanFile(path)
	}
	decisions := obj(readObject(a.state("artifact-curation.json"))["decisions"])
	for _, raw := range list(m["artifacts"]) {
		item := obj(raw)
		row := plus(item, Object{"hash": item["sha256"], "path": item["recorded_path"]})
		b := verified(a.blob(str(item["sha256"])), row, 2<<20)
		require(eligible(row, obj(decisions[str(item["id"])])) && passive(row, b) != "", "artifact no longer eligible")
	}
	// Reserve the sequence before the first request. A retry or a crash
	// after activation must retain the exact same manifest identity.
	state["sequence"] = seq
	state["updated_at"] = now()
	state["last_attempt"] = Object{"at": now(), "generation_id": k, "trigger": p.trigger}
	save(statePath, state)
	p.conflict = func(code string, current int) {
		state["sequence"] = max(seq, current)
		save(statePath, state)
		abandonPending(root, pending, code)
	}
	remote := p.request(ctx, "POST", "/generations", "", m)
	pending["begun"] = true
	save(pendingPath, pending)
	prefix := "/generations/" + k
	uploaded := []string{}
	if !yes(remote["duplicate"]) && remote["state"] != "active" {
		if remote["state"] == "failed" {
			abandonPending(root, pending, "remote generation failed")
			require(false, "remote generation failed")
		}
		for _, part := range []string{"snapshot", "status"} {
			if !yes(obj(remote["present"])[part]) && !yes(remote[part+"_present"]) {
				p.request(ctx, "PUT", prefix+"/"+part, filepath.Join(work, str(obj(m[part])["path"])), nil)
			}
		}
		for _, raw := range list(m["artifacts"]) {
			sum := str(obj(raw)["sha256"])
			if slices.Contains(uploaded, sum) || slices.Contains(stringsOf(remote["existing_artifacts"]), sum) {
				continue
			}
			p.request(ctx, "PUT", "/artifacts/"+sum, a.blob(sum), nil)
			uploaded = append(uploaded, sum)
		}
		result := p.request(ctx, "POST", prefix+"/commit", "", nil)
		require(result["state"] == "active" || yes(result["duplicate"]) || yes(result["ok"]), "activation not confirmed")
	}
	state["sequence"] = seq
	state["last_generation_id"] = k
	state["last_success_at"] = now()
	state["updated_at"] = now()
	cachePath := filepath.Join(root, "uploaded.json")
	cache := readObject(cachePath)
	for _, raw := range list(m["artifacts"]) {
		item := obj(raw)
		cache[str(item["sha256"])] = Object{"size": item["size"], "uploaded_at": now()}
	}
	save(cachePath, cache)
	state["last_result"] = Object{"ok": true, "generation_id": k, "sequence": seq, "state": "active", "uploaded_artifacts": len(uploaded), "skipped_artifacts": len(list(m["artifacts"])) - len(uploaded), "trigger": p.trigger, "at": now()}
	save(statePath, state)
	check(os.Remove(pendingPath))
	check(os.RemoveAll(work))
	return plus(fields(m, "source_id sequence generation_id manifest_sha256 counts counts_scope"), Object{"ok": true, "state": "published", "artifacts": Object{"uploaded": uploaded}})
}
func randBytes(n int) []byte { b := make([]byte, n); rand.Read(b); return b }
func (a *app) triggerPublish() {
	if contains(os.Getenv("GOCHUJANG_PUBLISH_DISABLE_TRIGGER"), "true 1 on yes") || !exists(envFile()) && os.Getenv("GOCHUJANG_PUBLISH_TOKEN") == "" && os.Getenv("GOCHUJANG_INGEST_TOKEN") == "" {
		return
	}
	exe, e := os.Executable()
	if e != nil {
		return
	}
	cmd := exec.Command(exe, "--root", a.root, "publish", "--trigger", "session")
	cmd.SysProcAttr = &syscall.SysProcAttr{Setsid: true}
	if cmd.Start() == nil {
		// Reap each detached child while an unattended loop stays alive.
		go func() { _ = cmd.Wait() }()
	}
}
