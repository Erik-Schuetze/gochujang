package main

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func service(t *testing.T, a *app) *api {
	t.Helper()
	h := &api{app: a, host: "127.0.0.1", mode: "live", port: 0, syncStale: 1800, quiet: true}
	t.Setenv("GOCHUJANG_API_TOKEN", "observatory-test-token")
	t.Setenv("GOCHUJANG_API_TOKEN_FILE", "")
	h.configure()
	return h
}
func fetch(t *testing.T, h http.Handler, method, path string, code int) Object {
	t.Helper()
	req := httptest.NewRequest(method, path, nil)
	req.Header.Set("Authorization", "Bearer observatory-test-token")
	response := httptest.NewRecorder()
	h.ServeHTTP(response, req)
	if response.Code != code {
		t.Fatalf("%s %s got %d: %s", method, path, response.Code, clip(response.Body.String(), 400))
	}
	if method == "HEAD" {
		if response.Body.Len() != 0 {
			t.Error("HEAD returned body")
		}
		return nil
	}
	var result Object
	if e := json.Unmarshal(response.Body.Bytes(), &result); e != nil {
		t.Fatalf("%s decoding: %v", path, e)
	}
	return result
}
func TestAPIRoutes(t *testing.T) {
	a := fixture(t)
	r := a.runOne(t.Context(), options{mode: "open", mock: true})
	h := service(t, a)
	spec := fetch(t, h, "GET", "/v1/openapi.json", 200)
	for path := range obj(spec["paths"]) {
		if strings.Contains(path, "{id}") {
			continue
		}
		if path == "/v1/memory/search" {
			path += "?q=synthetic"
		}
		fetch(t, h, "GET", path, 200)
	}
	for table := range filters {
		key := str(a.scalar("SELECT id FROM " + table + " LIMIT 1"))
		if key == "" {
			continue
		}
		doc := fetch(t, h, "GET", "/v1/"+strings.ReplaceAll(table, "_", "-")+"/"+key, 200)
		if str(doc["id"]) != key {
			t.Error(table, doc)
		}
	}
	for path, n := range map[string]int{"/v1/observations": 0, "/v1/observations?include_mock=1": 0, "/v1/observations?include_mock=1&include_synthetic=1": 3, "/v1/sessions?provenance=mock": 1} {
		doc := fetch(t, h, "GET", path, 200)
		if len(list(doc["items"])) != n {
			t.Errorf("%s unexpected count", path)
		}
	}
	fetch(t, h, "GET", "/v1/sessions?limit=0", 400)
	fetch(t, h, "GET", "/v1/sessions?limit=1&limit=2", 400)
	fetch(t, h, "GET", "/v1/sessions?typo=x", 400)
	fetch(t, h, "GET", "/v1/no-such-resource", 404)
	fetch(t, h, "POST", "/v1/sessions", 405)
	fetch(t, h, "HEAD", "/v1/sessions", 200)
	if str(r["session_id"]) != str(obj(fetch(t, h, "GET", "/v1/current?raw=true", 200)["session"])["id"]) {
		t.Fatal("missing raw session")
	}
	v := h.pin()
	defer v.close()
	if _, e := v.db.Exec("DELETE FROM sessions"); e == nil {
		t.Fatal("API connection is writable")
	}
}
func TestAPIToken(t *testing.T) {
	a := fixture(t)
	h := service(t, a)
	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, httptest.NewRequest("GET", "/v1/health", nil))
	if rec.Code != 401 || strings.Contains(rec.Body.String(), h.token) {
		t.Fatal(rec.Body)
	}
	t.Setenv("GOCHUJANG_API_TOKEN", "")
	if attempt(func() { (&api{app: a, host: "0.0.0.0"}).configure() }) == nil {
		t.Fatal("unauthenticated LAN server")
	}
}
func TestVerifiedContentAndReplicaPin(t *testing.T) {
	a := fixture(t)
	s := toolSession(t, a, "open")
	r := invoke(t, s, "fs_write", Object{"path": "/artifacts/hello.json", "content": `{"value":7}`})
	k := str(r["artifact_id"])
	row := a.need("artifacts", k)
	sum := str(row["hash"])
	save(a.state("artifact-curation.json"), Object{"version": 1, "decisions": Object{k: Object{"recommendation": "eligible", "sha256": sum, "size": row["size"]}}})
	check(os.Remove(a.path("lab/artifacts/hello.json")))
	h := service(t, a)
	path := "/v1/artifacts/" + k + "/content"
	if integer(fetch(t, h, "GET", path, 200)["value"]) != 7 {
		t.Fatal("blob mismatch")
	}
	root := t.TempDir()
	h.mode = "replica"
	h.replica = root
	fetch(t, h, "GET", "/v1/health", 503)
	for i := 1; i <= 2; i++ {
		tmp := must(os.MkdirTemp(root, "staging-"))
		m := a.buildSnapshot(tmp, "src-"+strings.Repeat("a", 32), i)
		gid := str(m["generation_id"])
		dir(filepath.Join(root, "generations"))
		check(os.Rename(tmp, filepath.Join(root, "generations", gid)))
		atomic(filepath.Join(root, "artifacts", sum), safeRead(a.blob(sum), 1024))
		save(filepath.Join(root, "current.json"), Object{"generation_id": gid, "received_at": now()})
		doc := fetch(t, h, "GET", "/v1/current", 200)
		if obj(doc["sync"])["generation_id"] != gid || yes(obj(doc["session"])["current"]) {
			t.Fatal("mixed generation or false liveness")
		}
		fetch(t, h, "GET", path, 200)
	}
	atomic(filepath.Join(root, "artifacts", sum), []byte(`{"value":8}`))
	fetch(t, h, "GET", path, 409)
}
