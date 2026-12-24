package main

import (
	"encoding/base64"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"net/netip"
	"os"
	"strings"
	"sync"
	"testing"
)

func TestPublicationScreen(t *testing.T) {
	for _, v := range []string{"Authorization: Bearer abcdefghijklmnop", "/etc//passwd", "/etc/./shadow", "/home/name/.ssh", "https://example.org/?url=%252Fhome%252Falice", "x Password=not_real", `\u002fetc\u002fpasswd`, base64.StdEncoding.EncodeToString([]byte("/home/name/private"))} {
		if !sensitive(v) {
			t.Errorf("sensitive input accepted %q", v)
		}
	}
	for _, v := range []string{"ordinary observations", "https://example.org/data/article.pdf", "https://example.org/wiki/Test_(text)", "https://example.org/?q=/tmp/paper"} {
		if sensitive(v) {
			t.Errorf("false positive %q", v)
		}
	}
	for _, addr := range []string{"127.0.0.1", "::1", "10.0.0.1", "192.168.10.11", "::ffff:10.1.1.1", "100.64.0.1", "169.254.169.254", "fe80::1", "fc00::1", "2001:db8::1", "192.0.2.1"} {
		if publicAddr(netip.MustParseAddr(addr)) {
			t.Error(addr)
		}
	}
	if !publicAddr(netip.MustParseAddr("8.8.8.8")) {
		t.Fatal("ordinary public IP rejected")
	}
}
func TestSnapshotRefusesSecrets(t *testing.T) {
	a := fixture(t)
	a.indexed("notes", "N", "", Object{"text": "password=deliberate-test-marker"})
	if err := attempt(func() { a.publish(t.Context(), publisher{dry: true}) }); err == nil || strings.Contains(err.Error(), "deliberate-test-marker") {
		t.Fatal("secret leaked or publication accepted")
	}
	if exists(a.state("publish/pending.json")) {
		t.Fatal("dry run created pending upload")
	}
}
func TestResumePublication(t *testing.T) {
	a := fixture(t)
	a.indexed("notes", "N", "", Object{"text": "ambient observations"})
	s := toolSession(t, a, "open")
	r0 := invoke(t, s, "fs_write", Object{"path": "/artifacts/hello.txt", "content": "a public observation"})
	key := str(r0["artifact_id"])
	row := a.need("artifacts", key)
	sum := str(row["hash"])
	save(a.state("artifact-curation.json"), Object{"version": 1, "decisions": Object{key: Object{"recommendation": "eligible", "sha256": sum, "size": row["size"]}}})
	var mu sync.Mutex
	uploads := 0
	attempts := 0
	generationID := ""
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		mu.Lock()
		defer mu.Unlock()
		if r.Header.Get("Authorization") != "Bearer test-only" {
			t.Error("missing authorization")
		}
		if r.URL.Path == "/generations" {
			var m Object
			if err := json.NewDecoder(r.Body).Decode(&m); err != nil {
				t.Error(err)
			}
			if generationID == "" {
				generationID = str(m["generation_id"])
			} else if m["generation_id"] != generationID {
				t.Error("rebuilt pending generation")
			} else {
				fmt.Fprintf(w, `{"existing_artifacts":[%q]}`, sum)
				return
			}
		} else if strings.HasSuffix(r.URL.Path, "/commit") {
			attempts++
			if uploads != 1 {
				t.Errorf("got %d artifact uploads before commit %d", uploads, attempts)
			}
			if attempts == 1 {
				http.Error(w, "unavailable", 503)
				return
			}
			fmt.Fprint(w, `{"state":"active"}`)
			return
		} else {
			if r.Method != "PUT" {
				t.Error(r.Method)
			}
			if r.URL.Path == "/artifacts/"+sum {
				uploads++
				if data, e := io.ReadAll(r.Body); e != nil || hash(data) != sum {
					t.Error("artifact body mismatch")
				}
			} else {
				io.Copy(io.Discard, r.Body)
			}
		}
		fmt.Fprint(w, "{}")
	}))
	defer server.Close()
	t.Setenv("GOCHUJANG_PUBLISH_ENV_FILE", a.path("absent.env"))
	t.Setenv("GOCHUJANG_PUBLISH_ALLOW_INSECURE_HTTP", "1")
	p := publisher{url: server.URL, token: "test-only", attempts: 1}
	if attempt(func() { a.publish(t.Context(), p) }) == nil || !exists(a.state("publish/pending.json")) {
		t.Fatal("pending publication lost")
	}
	r := a.publish(t.Context(), p)
	if r["state"] != "published" || integer(r["sequence"]) != 1 || exists(a.state("publish/pending.json")) {
		t.Fatal(r)
	}
}
func TestBlobRecoveryRequiresExactMatch(t *testing.T) {
	a := fixture(t)
	s := toolSession(t, a, "open")
	r := invoke(t, s, "fs_write", Object{"path": "/artifacts/example.txt", "content": "original"})
	row := a.get("artifacts", r["artifact_id"])
	blob := a.blob(str(row["hash"]))
	check(os.Remove(blob))
	path := a.path("lab/artifacts/example.txt")
	atomic(path, []byte("altered"))
	if attempt(func() { a.recoverBlob(row) }) == nil || exists(blob) {
		t.Fatal("recovered corrupt data")
	}
	atomic(path, []byte("original"))
	a.recoverBlob(row)
	verified(blob, row, 100)
}

func TestPublishSchemaAndAbandon(t *testing.T) {
	a := fixture(t)
	verifySchema(a.store)
	a.exec("CREATE TABLE private_data(id, memo)")
	if attempt(func() { verifySchema(a.store) }) == nil {
		t.Fatal("unexpected application table admitted")
	}
	root := a.state("publish")
	k := "g-0000000001-0011223344556677"
	dir(root + "/pending/" + k)
	pending := Object{"generation_id": k, "sequence": 1}
	save(root+"/pending.json", pending)
	abandonPending(root, pending, "forced fresh generation")
	entries := must(os.ReadDir(root + "/abandoned"))
	if len(entries) != 1 || exists(root+"/pending.json") || !exists(root+"/abandoned/"+entries[0].Name()+"/pending.json") {
		t.Fatal("staging files lost")
	}
}
