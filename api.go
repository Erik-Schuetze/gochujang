package main

import (
	"context"
	"crypto/subtle"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"log"
	"mime"
	"net"
	"net/http"
	"net/netip"
	"net/url"
	"os"
	"path/filepath"
	"slices"
	"strconv"
	"strings"
	"time"
)

type api struct {
	*app
	host, mode, replica, token, tokenPath           string
	port, stale, syncStale, defaultSize, maxSize    int
	networks, origins                               multiFlag
	allow                                           []netip.Prefix
	quiet, initToken, force, checkOnly, printConfig bool
	started                                         time.Time
}
type multiFlag []string

func (m *multiFlag) String() string     { return strings.Join(*m, ",") }
func (m *multiFlag) Set(s string) error { *m = append(*m, s); return nil }
func (h *api) configure() {
	c := h.section("api")
	env := func(k string) string { return os.Getenv("GOCHUJANG_API_" + k) }
	h.host = first(h.host, env("HOST"), str(c["host"]))
	if h.port < 0 {
		h.port = must(strconv.Atoi(first(env("PORT"), str(c["port"]))))
	}
	h.mode = first(h.mode, env("MODE"), str(c["mode"]), "live")
	require(contains(h.mode, "live replica") && h.port >= 0 && h.port <= 65535, "invalid API mode or port")
	h.replica = must(filepath.Abs(expand(first(h.replica, os.Getenv("GOCHUJANG_REPLICA_ROOT"), str(c["replica_root"]), "/data"))))
	h.stale = integer(first(env("STATUS_STALE_SECONDS"), str(c["status_stale_seconds"])))
	if h.syncStale < 0 {
		h.syncStale = integer(first(env("SYNC_STALE_SECONDS"), os.Getenv("GOCHUJANG_SYNC_STALE_SECONDS"), str(c["sync_stale_seconds"]), "1800"))
	}
	h.defaultSize = integer(c["default_page_size"])
	h.maxSize = integer(c["max_page_size"])
	require(h.defaultSize > 0 && h.defaultSize <= h.maxSize && h.maxSize <= 5000 && h.stale >= 0 && h.syncStale >= 0, "invalid page size or freshness limit")
	h.quiet = h.quiet || !yes(c["log_requests"])
	if len(h.networks) == 0 {
		h.networks = stringsOf(c["allowed_networks"])
		if env("ALLOWED_NETWORKS") != "" {
			h.networks = strings.Split(env("ALLOWED_NETWORKS"), ",")
		}
	}
	for _, n := range h.networks {
		n = strings.TrimSpace(n)
		if ip, e := netip.ParseAddr(n); e == nil {
			h.allow = append(h.allow, netip.PrefixFrom(ip, ip.BitLen()))
		} else {
			h.allow = append(h.allow, must(netip.ParsePrefix(n)))
		}
	}
	if len(h.origins) == 0 {
		h.origins = stringsOf(c["cors_origins"])
	}
	for i, v := range h.origins {
		u := must(url.Parse(v))
		require(contains(u.Scheme, "https http") && u.Host != "" && u.User == nil && !strings.Contains(v, "*"), "invalid CORS origin")
		h.origins[i] = strings.TrimSuffix(v, "/")
	}
	explicit := first(h.tokenPath, env("TOKEN_FILE"))
	h.tokenPath = expand(first(explicit, str(c["token_file"]), "state/api.token"))
	if !filepath.IsAbs(h.tokenPath) {
		h.tokenPath = h.path(h.tokenPath)
	}
	if h.initToken {
		require(h.force || !exists(h.tokenPath), "token already exists")
		atomic(h.tokenPath, []byte(base64.RawURLEncoding.EncodeToString(randBytes(32))+"\n"))
		return
	}
	if explicit != "" {
		h.token = privateFile(h.tokenPath)
		require(h.token != "", "empty API token file")
	} else if env("TOKEN") != "" {
		h.token = env("TOKEN")
	} else if exists(h.tokenPath) {
		h.token = privateFile(h.tokenPath)
		require(h.token != "", "empty API token file")
	}
	require(h.token == "" || len(h.token) >= 16, "API token must be at least 16 characters")
	require(net.ParseIP(h.host).IsLoopback() || h.host == "localhost" || h.token != "", "non-loopback API requires authentication")
	h.started = time.Now()
}
func (h *api) serve(ctx context.Context) {
	h.configure()
	if h.initToken {
		fmt.Println("Created", h.tokenPath)
		return
	}
	info := Object{"host": h.host, "port": h.port, "mode": h.mode, "read_only": true, "auth_required": h.token != "", "allowed_networks": h.networks, "cors_origins": h.origins}
	if h.checkOnly {
		v := h.pin()
		defer v.close()
		info["schema_version"] = v.scalar("PRAGMA user_version")
		info["ok"] = true
		info["database"] = Object{"ok": true, "query_only": yes(v.scalar("PRAGMA query_only"))}
	}
	if h.checkOnly || h.printConfig {
		printJSON(info)
		return
	}
	ln := must(net.Listen("tcp", net.JoinHostPort(h.host, str(h.port))))
	server := http.Server{Handler: h, ReadHeaderTimeout: 5 * time.Second, ReadTimeout: 15 * time.Second, WriteTimeout: 60 * time.Second, IdleTimeout: 30 * time.Second, MaxHeaderBytes: 32768}
	fmt.Fprintln(os.Stderr, "Observatory listening on", ln.Addr())
	done := make(chan struct{})
	go func() {
		<-ctx.Done()
		shutdown, cancel := context.WithTimeout(context.Background(), 10*time.Second)
		defer cancel()
		server.Shutdown(shutdown)
		close(done)
	}()
	if e := server.Serve(ln); e != http.ErrServerClosed {
		check(e)
	} else {
		<-done
	}
}

type requestView struct {
	view
	dbPath, statusPath, blobs string
	sync                      Object
	api                       *api
	raw                       bool
}

func age(v any) float64 {
	t, e := time.Parse(time.RFC3339Nano, str(v))
	if e != nil {
		return 0
	}
	return max(0, time.Since(t).Seconds())
}
func (h *api) pin() *requestView {
	v := &requestView{api: h, dbPath: h.state("gochujang.db"), statusPath: h.state("status.json"), blobs: h.state("artifact-store/blobs")}
	mode := "ro"
	if h.mode == "replica" {
		current := filepath.Join(h.replica, "current.json")
		c := readObject(current)
		k := first(str(c["generation_id"]), str(obj(c["generation"])["id"]))
		require(generation.MatchString(k), "invalid or missing generation")
		root := filepath.Join(h.replica, "generations", k)
		require(must(os.Lstat(root)).IsDir(), "invalid generation root")
		m := readObject(filepath.Join(root, "manifest.json"))
		c = plus(m, c)
		received := first(str(c["received_at"]), str(c["activated_at"]), str(c["committed_at"]), must(os.Stat(current)).ModTime().Format(time.RFC3339))
		v.sync = plus(fields(c, "source_id sequence schema_version"), Object{"mode": "replica", "available": true, "generation_id": k, "received_at": received, "snapshot_created_at": first(str(c["snapshot_created_at"]), str(c["created_at"])), "age_seconds": age(received), "stale": age(received) > float64(h.syncStale), "stale_after_seconds": h.syncStale, "artifact_count": integer(first(str(c["artifact_count"]), str(obj(m["counts"])["artifacts"])))})
		v.dbPath = filepath.Join(root, "snapshot/gochujang.db")
		v.statusPath = filepath.Join(root, "status/status.json")
		v.blobs = filepath.Join(h.replica, "artifacts")
		mode = "immutable"
	}
	require(must(os.Lstat(v.dbPath)).Mode().IsRegular(), "missing database")
	v.store = openStore(v.dbPath, mode)
	if err := attempt(func() {
		require(integer(v.scalar("SELECT count(*) FROM sqlite_master WHERE type='table' AND name IN ('sessions','observations','questions','steps')")) == 4, "incompatible database")
	}); err != nil {
		v.close()
		check(err)
	}
	return v
}

type apiErr struct {
	status    int
	code, msg string
}

func (e apiErr) Error() string            { return e.msg }
func reject(status int, code, msg string) { check(apiErr{status, code, msg}) }
func bad(ok bool, msg string) {
	if !ok {
		reject(400, "bad_request", msg)
	}
}
func found(ok bool) {
	if !ok {
		reject(404, "not_found", "resource not found")
	}
}
func boolParam(q url.Values, k string, d bool) bool {
	if !q.Has(k) {
		return d
	}
	v := strings.ToLower(q.Get(k))
	bad(contains(v, "1 0 true false yes no on off"), "invalid boolean")
	return contains(v, "1 true yes on")
}
func intParam(q url.Values, k string, d, lo, hi int) int {
	if !q.Has(k) {
		return d
	}
	n, e := strconv.Atoi(q.Get(k))
	bad(e == nil && n >= lo && n <= hi, "invalid "+k)
	return n
}
func only(q url.Values, keys string) {
	for k, v := range q {
		bad(len(v) == 1 && (k == "pretty" || contains(k, keys)), "unknown or duplicate query parameter")
	}
}
func (h *api) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	head := w.Header()
	head.Set("Cache-Control", "no-store")
	head.Set("X-Content-Type-Options", "nosniff")
	head.Set("Referrer-Policy", "no-referrer")
	head.Set("X-Request-Id", id("req"))
	head.Set("Content-Security-Policy", "default-src 'none'; frame-ancestors 'none'")
	if !h.quiet {
		log.Printf("%s %q", r.Method, r.URL.EscapedPath())
	}
	status := 200
	var body []byte
	err := attempt(func() {
		if len(h.allow) > 0 {
			host, _, _ := net.SplitHostPort(r.RemoteAddr)
			ip, e := netip.ParseAddr(host)
			if e != nil || !slices.ContainsFunc(h.allow, func(p netip.Prefix) bool { return p.Contains(ip.Unmap()) }) {
				reject(403, "client_forbidden", "source address forbidden")
			}
		}
		origin := r.Header.Get("Origin")
		if origin != "" && slices.Contains(h.origins, origin) {
			head.Set("Access-Control-Allow-Origin", origin)
			head.Set("Vary", "Origin")
			head.Set("Access-Control-Expose-Headers", "X-Request-Id, ETag, Content-Disposition")
		}
		if r.Method == "OPTIONS" {
			if origin != "" && head.Get("Access-Control-Allow-Origin") == "" {
				reject(403, "cors_forbidden", "origin forbidden")
			}
			head.Set("Access-Control-Allow-Headers", "Authorization, Content-Type, If-None-Match")
			head.Set("Access-Control-Allow-Methods", "GET, HEAD, OPTIONS")
			status = 204
			return
		}
		if r.Method != "GET" && r.Method != "HEAD" {
			head.Set("Allow", "GET, HEAD, OPTIONS")
			reject(405, "method_not_allowed", "read-only service")
		}
		if h.token != "" && subtle.ConstantTimeCompare([]byte(r.Header.Get("Authorization")), []byte("Bearer "+h.token)) != 1 && subtle.ConstantTimeCompare([]byte(r.Header.Get("X-API-Key")), []byte(h.token)) != 1 {
			head["WWW-Authenticate"] = []string{`Bearer realm="gochujang-observatory"`}
			reject(401, "unauthorized", "a valid bearer token is required")
		}
		q, e := url.ParseQuery(r.URL.RawQuery)
		bad(e == nil, "invalid query")
		pretty := boolParam(q, "pretty", false)
		path := strings.Trim(r.URL.Path, "/")
		found(path == "" || path == "v1" || strings.HasPrefix(path, "v1/"))
		parts := strings.Split(strings.TrimPrefix(strings.TrimPrefix(path, "v1"), "/"), "/")
		resource := parts[0]
		if resource == "openapi.json" && len(parts) == 1 {
			only(q, "")
			body = must(files.ReadFile("docs/openapi.json"))
			return
		}
		var doc Object
		if len(parts) == 1 && contains(resource, "capabilities self-model skills") || resource == "" {
			only(q, "")
			doc = h.about(resource)
		} else if resource == "sync" && h.mode == "live" {
			doc = Object{"object": "sync", "mode": "live", "available": false}
		} else {
			var v *requestView
			if problem := attempt(func() { v = h.pin() }); problem != nil {
				if resource == "health" {
					status = 503
					doc = Object{"object": "health", "status": "unavailable", "mode": h.mode, "database": Object{"ok": false, "available": false}, "gochujang": Object{"state": "unknown", "reachability": "unknown"}, "sync": Object{"available": false}}
				} else if h.mode == "replica" {
					reject(503, "replica_unavailable", "no readable generation")
				} else {
					reject(503, "database_unavailable", "database unavailable")
				}
			} else {
				defer v.close()
				v.raw = boolParam(q, "raw", false)
				v.mock = v.raw || boolParam(q, "include_mock", false)
				v.synth = v.raw || boolParam(q, "include_synthetic", false)
				if resource == "artifacts" && len(parts) == 3 && parts[2] == "content" {
					only(q, "")
					body, status = v.content(parts[1], head, r)
					return
				}
				doc = v.route(parts, q)
			}
		}
		doc["api_version"] = "v1"
		if _, ok := doc["generated_at"]; !ok {
			doc["generated_at"] = now()
		}
		if pretty {
			body = must(json.MarshalIndent(doc, "", "  "))
		} else {
			body = []byte(encode(doc))
		}
	})
	if err != nil {
		failure := apiErr{500, "internal_error", "request could not be completed"}
		if !errors.As(err, &failure) {
			log.Printf("API request failed: %v", err)
		}
		status = failure.status
		body = []byte(encode(Object{"object": "error", "api_version": "v1", "error": Object{"status": status, "message": failure.msg, "code": failure.code}}))
	}
	if status != 204 && status != 304 {
		if head.Get("Content-Type") == "" {
			head.Set("Content-Type", "application/json; charset=utf-8")
		}
		head.Set("Content-Length", str(len(body)))
	}
	w.WriteHeader(status)
	if r.Method != "HEAD" && len(body) > 0 {
		w.Write(body)
	}
}
func (h *api) about(resource string) Object {
	paths := obj(obj(decode(string(must(files.ReadFile("docs/openapi.json")))))["paths"])
	switch resource {
	case "skills":
		list := []Object{}
		if h.mode == "live" {
			_ = attempt(func() {
				for path, f := range inspect(h.path("lab/skills")) {
					if !f.directory {
						list = append(list, Object{"path": path, "size": f.size, "name": filepath.Base(path)})
					}
				}
			})
		}
		return Object{"object": "skills", "available": h.mode == "live", "items": list, "count": len(list), "read_only": true}
	case "self-model":
		return Object{"object": "self_model", "available": false, "implemented": false, "reason": "Self-model is not implemented in M1."}
	case "capabilities":
		return Object{"object": "capabilities", "mode": h.mode, "release": "0.1.0", "read_only": true, "auth_required": h.token != "", "endpoints": paths, "capabilities": Object{"self_model": Object{"available": false}, "controls": Object{"available": false}, "sessions": Object{"available": exists(h.state("gochujang.db"))}, "research_graph": Object{"available": true, "derived": true}, "threads": Object{"available": true, "derived": true}, "skills": Object{"available": h.mode == "live"}, "artifact_content": Object{"available": true}}}
	}
	return Object{"object": "index", "name": "Gochujang Observatory API", "read_only": true, "mode": h.mode, "openapi": "/v1/openapi.json", "endpoints": paths}
}
func (v *requestView) artifact(r Object) (string, string, bool) {
	sum := str(r["hash"])
	if !shaPattern.MatchString(sum) {
		return "", "", false
	}
	path := filepath.Join(v.blobs, sum)
	info, e := os.Lstat(path)
	ext := strings.ToLower(filepath.Ext(str(r["name"])))
	ct := map[string]string{".json": "application/json; charset=utf-8", ".txt": "text/plain; charset=utf-8", ".md": "text/plain; charset=utf-8", ".csv": "text/csv; charset=utf-8", ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif", ".webp": "image/webp"}[ext]
	return path, first(ct, "application/octet-stream"), e == nil && info.Mode().IsRegular() && info.Size() == int64(integer(r["size"]))
}
func (v *requestView) content(k string, h http.Header, r *http.Request) ([]byte, int) {
	row := v.get("artifacts", k)
	found(row != nil)
	path, ct, ok := v.artifact(row)
	if !shaPattern.MatchString(str(row["hash"])) {
		reject(403, "artifact_forbidden", "unverified artifact")
	}
	found(ok)
	var data []byte
	if attempt(func() { data = verified(path, row, 200<<20) }) != nil {
		reject(409, "artifact_mismatch", "integrity check failed")
	}
	etag := `"` + str(row["hash"]) + `"`
	h["ETag"] = []string{etag}
	for _, candidate := range strings.Split(r.Header.Get("If-None-Match"), ",") {
		if strings.TrimPrefix(strings.TrimSpace(candidate), "W/") == etag || candidate == "*" {
			return nil, 304
		}
	}
	disp := "inline"
	if ct == "application/octet-stream" {
		disp = "attachment"
	}
	h.Set("Content-Disposition", mime.FormatMediaType(disp, map[string]string{"filename": filepath.Base(str(row["name"]))}))
	h.Set("Content-Type", ct)
	return data, 200
}
