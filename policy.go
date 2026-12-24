package main

import (
	"bytes"
	"context"
	"encoding/base64"
	"encoding/csv"
	"encoding/json"
	"net/http"
	"net/url"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"unicode"
	"unicode/utf8"
)

var (
	secretKey    = regexp.MustCompile(`(?i)(api[_-]?key|secret|private[_-]?key|password|passwd|authorization|access[_-]?key|credential|(?:^|_)token$|^bearer$|^auth$)`)
	credential   = regexp.MustCompile(`(?i)-----BEGIN[ A-Z0-9]*PRIVATE KEY|(?:bearer|basic)\s+[a-z0-9._~+/=-]{8,}|(?:sk-(?:proj-|ant-)?|gsk_|hf_|AKIA|ASIA|gh[pousr]_|github_pat_|xox[baprs]-|AIza|glpat-|npm_|pypi-)[a-z0-9._-]{10,}|https?://[^/\s?#]+@|(?:api[_-]?key|token|password|passwd|private[_-]?key|secret|authorization)["']?\s*[:=]\s*["']?[a-z0-9._~+/-]{4,}`)
	hostPath     = regexp.MustCompile(`(?i)(?:^|[^a-z0-9])/(?:home|users|root|tmp|opt|usr|run|etc|proc|var|mnt|data|bin|sbin|srv)/[^\s"'<>,;\\]*|(?:^|[^a-z0-9])[a-z]:[\\/][a-z0-9._-]{3,}`)
	criticalPath = regexp.MustCompile(`(?i)/(?:etc/(?:passwd|shadow|group|gshadow|hosts|sudoers)\b|etc/ssh/|(?:home|users)/[^/?#\s"'<>]+|root/|var/(?:lib|log)/|run/|proc/(?:[0-9]+|self/(?:cmdline|environ|fd|cwd|root|exe)))`)
	urlSpan      = regexp.MustCompile(`(?i)https?://[^\s"'<>\\\p{Z}\p{C}]+`)
	b64          = regexp.MustCompile(`[a-zA-Z0-9+/_-]{16,}={0,2}`)
	escapes      = regexp.MustCompile(`\\(?:u[0-9a-fA-F]{4}|x[0-9a-fA-F]{2}|.)`)
	paths        = regexp.MustCompile(`/[^\s"'<>\\?#,;]*`)
)

func unsafeText(v string) bool {
	if credential.MatchString(v) || criticalPath.MatchString(v) {
		return true
	}
	if strings.Contains(v, "//") || strings.Contains(v, "/./") || strings.Contains(v, "/../") {
		canonical := paths.ReplaceAllStringFunc(v, filepath.Clean)
		if criticalPath.MatchString(canonical) {
			return true
		}
	}
	if strings.Contains(v, "/") || strings.Contains(v, "\\") {
		if strings.Contains(v, "://") {
			v = urlSpan.ReplaceAllString(v, " ")
		}
		return hostPath.MatchString(v)
	}
	return false
}
func sensitive(v string) bool {
	for i := 0; i <= 16; i++ {
		if unsafeText(v) {
			return true
		}
		if len(v) < 4 {
			return false
		}
		if i < 3 {
			for _, token := range b64.FindAllString(v, -1) {
				if len(token) > 4<<20 {
					return true
				}
				decoded, e := base64.RawStdEncoding.DecodeString(strings.TrimRight(strings.NewReplacer("-", "+", "_", "/").Replace(token), "="))
				if e == nil && unsafeText(string(decoded)) {
					return true
				}
			}
		}
		next := v
		if strings.Contains(v, "%") {
			next = percentEscape.ReplaceAllStringFunc(next, func(s string) string { p, _ := url.PathUnescape(s); return p })
		}
		if strings.Contains(next, "\\") {
			next = escapes.ReplaceAllStringFunc(next, func(s string) string {
				if s == `\/` {
					return "/"
				}
				if q, e := strconv.Unquote(`"` + s + `"`); e == nil {
					return q
				}
				return " "
			})
		}
		if next == v {
			return false
		}
		v = next
	}
	return true
}

var percentEscape = regexp.MustCompile("%[0-9a-fA-F]{2}")

func scrub(value any) any {
	switch v := value.(type) {
	case Object:
		out := Object{}
		for k, x := range v {
			if secretKey.MatchString(k) || contains(strings.ToLower(k), "argv cmdline command_line env environment pid host port owned binary executable template cwd root") {
				continue
			}
			if contains(k, "path model model_path stdout_path stderr_path frozen_dir directory log_path") && strings.Contains(str(x), "/") && (strings.HasPrefix(str(x), "/") || strings.Contains(str(x), "..") || strings.HasPrefix(str(x), "~")) {
				x = filepath.Base(str(x))
			}
			out[k] = scrub(x)
		}
		return out
	case []any:
		for i, x := range v {
			v[i] = scrub(x)
		}
		return v
	case string:
		if strings.HasPrefix(v, "http://") || strings.HasPrefix(v, "https://") {
			return v
		}
		return hostPath.ReplaceAllString(v, " [redacted]")
	default:
		return v
	}
}

// Deterministic policy always runs before curation and again before upload.
func passive(row Object, b []byte) string {
	if len(b) == 0 || len(b) > 2<<20 || sensitive(string(b)) {
		return ""
	}
	ext := strings.ToLower(filepath.Ext(str(row["path"])))
	name := strings.ToLower(filepath.Ext(str(row["name"])))
	types := obj(asset("extensions"))
	for _, suffix := range stringsOf(types["_ACTIVE_SUFFIXES"]) {
		if suffix == name || suffix == ext {
			return ""
		}
	}
	raster := map[string]string{".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp", ".gif": "image/gif"}
	if typ := raster[ext]; typ != "" {
		if http.DetectContentType(b) == typ {
			return "raster"
		}
		return ""
	}
	if !utf8.Valid(b) || bytes.IndexByte(b, 0) >= 0 {
		return ""
	}
	head := strings.ToLower(strings.TrimSpace(strings.TrimPrefix(string(b), "\ufeff")))
	for _, p := range []string{"<html", "<script", "<svg", "<?xml", "<!doctype", "<!xml", "%pdf-", "mz", "pk\x03\x04"} {
		if strings.HasPrefix(head, p) {
			return ""
		}
	}
	for _, r := range head {
		if unicode.IsControl(r) && !unicode.IsSpace(r) {
			return ""
		}
	}
	for k, raw := range types {
		if k == "_ACTIVE_SUFFIXES" {
			continue
		}
		for _, x := range stringsOf(raw) {
			if x == ext {
				switch ext {
				case ".json":
					if !json.Valid(b) {
						return ""
					}
				case ".ndjson", ".jsonl":
					for _, line := range bytes.Split(bytes.TrimSpace(b), []byte("\n")) {
						if !json.Valid(line) {
							return ""
						}
					}
				case ".csv", ".tsv":
					r := csv.NewReader(bytes.NewReader(b))
					if ext == ".tsv" {
						r.Comma = '\t'
					}
					if _, err := r.ReadAll(); err != nil {
						return ""
					}
				}
				return strings.ToLower(strings.TrimSuffix(strings.TrimPrefix(k, "_"), "_SUFFIXES"))
			}
		}
	}
	return ""
}
func eligible(row, decision Object) bool {
	return decision["recommendation"] == "eligible" && decision["sha256"] == row["hash"] && integer(row["size"]) == integer(decision["size"])
}
func (a *app) curate(ctx context.Context, titles bool, limit int) Object {
	cfg := a.section("curation")
	key, table, tokenKey := "curator", "artifacts", "max_tokens"
	where := "1"
	if titles {
		key, table, tokenKey = "title", "sessions", "title_max_tokens"
		where = "ended_at IS NOT NULL AND json_extract(config_json,'$.curated_title') IS NULL"
	}
	if limit <= 0 {
		limit = integer(cfg["max_"+map[bool]string{true: "titles", false: "artifacts"}[titles]+"_per_run"])
	}
	defer lock(a.state("locks/" + key + ".lock"))()
	path := a.state("artifact-curation.json")
	decisions := obj(readObject(path)["decisions"])
	if decisions == nil {
		decisions = Object{}
	}
	attempted, updated := 0, 0
	for _, row := range a.all("SELECT * FROM " + table + " WHERE " + where + " AND " + scopeSQL(table, false, false) + " ORDER BY rowid DESC") {
		if attempted >= limit || ctx.Err() != nil || a.stopped() != "" {
			break
		}
		k := str(row["id"])
		decision := obj(decisions[k])
		if !titles && decision["sha256"] == row["hash"] {
			continue
		}
		attempted++
		err := attempt(func() {
			payload := Object{}
			category := ""
			if titles {
				payload = Object{"session_id": k, "summary": row["summary"], "episodes": a.all("SELECT title,summary FROM episodes WHERE session_id=?", k), "steps": a.all("SELECT kind,substr(detail_json,1,700) detail FROM steps WHERE session_id=? ORDER BY n DESC LIMIT 10", k)}
			} else {
				if integer(row["size"]) <= 2<<20 {
					b := verified(a.blob(str(row["hash"])), row, 2<<20)
					category = passive(row, b)
					payload = Object{"artifact_id": k, "sha256": row["hash"], "name": row["name"], "preview": clip(string(b), 6000)}
				}
			}
			request := func() Object {
				child, cancel := context.WithTimeout(ctx, seconds(cfg["timeout_s"]))
				defer cancel()
				r := a.chat(child, []Object{{"role": "system", "content": obj(asset("prompts"))[key]}, {"role": "user", "content": clip(encode(payload), 12500)}}, nil, "", integer(cfg[tokenKey]), false, false)
				require(r.finish == "stop", "incomplete curator response")
				return obj(decode(strings.TrimSpace(r.content)))
			}
			if titles {
				doc := request()
				title := strings.TrimSpace(str(doc["title"]))
				require(doc["session_id"] == k && len(doc) == 2 && len(title) > 0 && len(title) <= 140 && !strings.ContainsAny(title, "\n\r<>") && !sensitive(title), "invalid title")
				a.exec("UPDATE sessions SET config_json=json_set(config_json,'$.curated_title',?,'$.curated_title_at',?,'$.curated_title_model',?) WHERE id=?", title, now(), a.section("server")["alias"], k)
			} else {
				decision := Object{"artifact_id": k, "sha256": row["hash"], "recommendation": "withhold", "exhibition": "archive", "reason": "deterministic policy"}
				if category == "raster" {
					decision["recommendation"] = "eligible"
				} else if category != "" {
					doc := request()
					require(len(doc) == 5 && doc["artifact_id"] == k && doc["sha256"] == row["hash"] && contains(str(doc["recommendation"]), "eligible withhold uncertain") && contains(str(doc["exhibition"]), "feature archive") && len(str(doc["reason"])) <= 200, "invalid curator decision")
					decision = doc
				}
				decision["size"] = row["size"]
				decision["category"] = category
				decision["created_at"] = now()
				decisions[k] = decision
				save(path, Object{"version": 1, "decisions": decisions})
			}
		})
		if err == nil {
			updated++
		}
	}
	return Object{"attempted": attempted, "updated": updated, "failed": attempted - updated}
}
