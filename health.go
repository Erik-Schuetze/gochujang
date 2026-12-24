package main

import (
	"crypto/subtle"
	"net"
	"os"
	"strings"
	"time"
)

func (h *api) loopback() bool { return h.host == "localhost" || net.ParseIP(h.host).IsLoopback() }
func (h *api) authorized(headers map[string][]string) bool {
	if h.token == "" {
		return true
	}
	value := func(k string) string {
		if len(headers[k]) == 1 {
			return strings.TrimSpace(headers[k][0])
		}
		return ""
	}
	presented := value("X-Api-Key")
	if auth := strings.Fields(value("Authorization")); len(auth) >= 2 && strings.EqualFold(auth[0], "bearer") {
		if len(auth) != 2 {
			return false
		}
		presented = auth[1]
	}
	return len(headers["Authorization"]) <= 1 && subtle.ConstantTimeCompare([]byte(presented), []byte(h.token)) == 1
}
func databaseInfo(v *requestView) Object {
	d := Object{"available": v != nil, "file": "state/gochujang.db", "api_known_schema_version": 2, "read_only": true, "missing_required_tables": []string{}}
	if v == nil {
		d["reason"] = "database unavailable"
		return d
	}
	if v.api.mode == "replica" {
		d["file"] = "snapshot/gochujang.db"
	}
	names := []string{}
	for _, r := range v.all("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name") {
		names = append(names, str(r["name"]))
	}
	version := integer(v.scalar("PRAGMA user_version"))
	d["schema_version"], d["schema_newer_than_api"] = version, version > 2
	d["journal_mode"] = v.scalar("PRAGMA journal_mode")
	d["tables_present"], d["table_count"] = names, len(names)
	for key, suffix := range map[string]string{"db_bytes": "", "wal_bytes": "-wal", "shm_bytes": "-shm"} {
		d[key] = 0
		if info, e := os.Lstat(v.dbPath + suffix); e == nil && info.Mode().IsRegular() {
			d[key] = info.Size()
		}
	}
	return d
}
func (h *api) capabilities() Object {
	var v *requestView
	_ = attempt(func() { v = h.pin() })
	if v != nil {
		defer v.close()
	}
	doc := obj(asset("capabilities"))
	entries := obj(doc["capabilities"])
	ready := false
	if v != nil {
		_ = attempt(func() { ready = readObject(v.statusPath)["generated_at"] != nil })
	}
	for k, raw := range entries {
		entry := obj(raw)
		switch k {
		case "health", "controls", "self_model", "dashboard":
		case "skills":
			skills := h.about("skills")
			entry["available"] = skills["available"]
			if yes(skills["available"]) {
				entry["count"] = skills["count"]
			} else {
				delete(entry, "count")
			}
		case "runtime_metrics":
			entry["available"] = v != nil || ready
		case "status_exports":
			entry["available"] = ready
		default:
			entry["available"] = v != nil
		}
	}
	if h.mode == "replica" {
		obj(entries["artifacts"])["mode"] = "content-addressed replica blobs"
		obj(entries["artifacts"])["roots"] = []string{}
	}
	schemes := []string{}
	if h.token != "" {
		schemes = []string{"bearer", "x-api-key"}
	}
	doc["authentication"] = Object{"required": h.token != "", "schemes": schemes, "loopback": h.loopback()}
	return plus(doc, Object{"object": "capabilities", "mode": h.mode, "release": "0.1.0", "read_only": true, "database": databaseInfo(v)})
}
func (h *api) health(v *requestView, export Object, state string, session Object) Object {
	db := databaseInfo(v)
	live := h.mode == "live"
	apiInfo := Object{"started_at": h.started, "read_only": true, "auth_required": h.token != "", "bind": Object{"host": h.host, "port": h.port, "loopback": h.loopback()}, "allowed_network_count": len(h.networks), "cors_origin_count": len(h.origins)}
	var last Object
	if v != nil {
		if step := v.latest("steps"); step != nil {
			last = fields(step, "id session_id n phase kind status created_at")
		}
	}
	g := Object{"state": state, "session": session, "last_step": last, "pause_requested": live && exists(h.state("PAUSE")), "stop_requested": live && exists(h.state("STOP")), "status_export": export}
	checks := []Object{}
	add := func(name string, ok bool, detail any) {
		checks = append(checks, Object{"name": name, "ok": ok, "detail": detail})
	}
	add("api", true, "process is serving")
	add("database", v != nil, first(str(db["reason"]), str(db["file"])))
	add("required_tables", v != nil, map[bool]string{true: "present", false: "unavailable"}[v != nil])
	add("status_export", yes(export["available"]), first(str(export["source"]), str(export["reason"])))
	add("schema_compatible", !yes(db["schema_newer_than_api"]), Object{"db": db["schema_version"], "api": 2})
	add("authentication", h.token != "" || h.loopback(), map[bool]string{true: "bearer token required", false: "loopback only"}[h.token != ""])
	status := "ok"
	if yes(db["schema_newer_than_api"]) || !yes(export["available"]) {
		status = "degraded"
	}
	out := Object{"object": "health", "release": "0.1.0", "mode": h.mode, "uptime_seconds": time.Since(h.started).Seconds(), "database": db, "api": apiInfo, "gochujang": g, "warnings": []string{}}
	if !live {
		sync := Object{"available": false, "mode": "replica", "stale": true, "stale_after_seconds": h.syncStale}
		if v != nil {
			sync = v.sync
		}
		out["sync"] = sync
		g["mode"] = "replica"
		g["reachability"] = "unknown"
		if session != nil {
			session["current"] = false
		}
		if yes(sync["stale"]) {
			status = "degraded"
		}
		if !yes(export["available"]) || yes(export["stale"]) || yes(sync["stale"]) || contains(state, "thinking acting running restoring repairing starting") {
			g["state"] = "unknown"
			g["last_reported_state"] = state
			g["last_reported_at"] = export["generated_at"]
		}
		add("replication", !yes(sync["stale"]), fields(sync, "generation_id stale"))
	}
	if v == nil {
		status = "unavailable"
	}
	out["checks"] = checks
	out["status"] = status
	return out
}
