package main

import (
	"database/sql"
	"fmt"
	"maps"
	"net/url"
	"regexp"
	"slices"
	"strings"

	_ "modernc.org/sqlite"
)

type database interface {
	Exec(string, ...any) (sql.Result, error)
	Query(string, ...any) (*sql.Rows, error)
}
type store struct {
	db *sql.DB
	q  database
}

func openStore(p, mode string) *store {
	u := url.URL{Scheme: "file", Path: p}
	u.RawQuery = "_pragma=busy_timeout(15000)&_pragma=foreign_keys(1)"
	switch mode {
	case "rw":
		u.RawQuery += "&_pragma=journal_mode(WAL)&_pragma=synchronous(FULL)&_txlock=immediate"
	case "copy":
		u.RawQuery += "&_pragma=secure_delete(ON)"
	case "ro", "immutable":
		u.RawQuery += "&mode=ro&_pragma=query_only(1)"
		if mode == "immutable" {
			u.RawQuery += "&immutable=1"
		}
	default:
		panic("unknown database mode")
	}
	dsn := u.String()
	if p == ":memory:" {
		dsn = p
	}
	db := must(sql.Open("sqlite", dsn))
	db.SetMaxOpenConns(1)
	if err := db.Ping(); err != nil {
		db.Close()
		check(err)
	}
	return &store{db, db}
}
func (s *store) close() { s.db.Close() }
func (s *store) transaction(fn func(*store)) {
	tx := must(s.db.Begin())
	defer tx.Rollback()
	fn(&store{s.db, tx})
	check(tx.Commit())
}
func (s *store) exec(query string, args ...any) sql.Result { return must(s.q.Exec(query, args...)) }
func (s *store) all(query string, args ...any) []Object {
	rows := must(s.q.Query(query, args...))
	defer rows.Close()
	names := must(rows.Columns())
	dst := make([]any, len(names))
	vs := make([]any, len(names))
	for i := range dst {
		dst[i] = &vs[i]
	}
	result := []Object{}
	for rows.Next() {
		check(rows.Scan(dst...))
		m := Object{}
		for i, k := range names {
			m[k] = vs[i]
		}
		result = append(result, m)
	}
	check(rows.Err())
	return result
}
func (s *store) one(query string, args ...any) Object {
	rows := s.all(query, args...)
	if len(rows) == 0 {
		return nil
	}
	return rows[0]
}
func (s *store) scalar(query string, args ...any) any {
	for _, v := range s.one(query, args...) {
		return v
	}
	return nil
}
func (s *store) get(table string, key any) Object {
	return s.one("SELECT * FROM "+table+" WHERE id=?", key)
}
func (s *store) need(table string, key any) Object {
	r := s.get(table, key)
	require(r != nil, "unknown %s id", table)
	return r
}

// Only compile-time table and column names are used for writes. User
// arguments are projected onto explicitly selected columns by each tool.
func (s *store) insert(table string, m Object) sql.Result {
	keys := slices.Sorted(maps.Keys(m))
	args := []any{}
	for _, k := range keys {
		args = append(args, m[k])
	}
	return s.exec("INSERT INTO "+table+" ("+strings.Join(keys, ",")+") VALUES (?"+strings.Repeat(",?", len(keys)-1)+")", args...)
}
func (s *store) record(table, prefix, sid string, m Object) string {
	if m["id"] == nil {
		m["id"] = id(prefix)
	}
	m["created_at"] = now()
	if sid != "" {
		m["session_id"] = sid
	}
	s.insert(table, m)
	return str(m["id"])
}

var indexFields = map[string]string{"observations": "obs_id content features_json", "episodes": "e_id title summary causal_summary", "notes": "n_id text", "theories": "t_id statement mechanism scope", "questions": "q_id text measurable_outcome falsification"}

func (s *store) migrate() {
	require(integer(s.scalar("PRAGMA user_version")) <= 2, "database is newer than this program")
	s.transaction(func(tx *store) {
		tx.exec(string(must(files.ReadFile("assets/schema.sql"))))
		for table, cols := range obj(asset("migrations")) {
			for _, v := range list(cols) {
				pair := list(v)
				if tx.scalar("SELECT 1 FROM pragma_table_info(?) WHERE name=?", table, pair[0]) == nil {
					tx.exec("ALTER TABLE " + table + " ADD COLUMN " + str(pair[0]) + " " + str(pair[1]))
				}
			}
		}
		tx.exec("INSERT OR IGNORE INTO schema_migrations VALUES(1,?,'initial M1 schema'),(2,?,'provenance and question lifecycle')", now(), now())
		tx.exec("PRAGMA user_version=2")
	})
}

// Maintain the existing FTS tables explicitly, allowing older clients to keep
// inserting their own index rows without triggers duplicating them.
func (s *store) index(table, key string) {
	cols := strings.Fields(indexFields[table])
	s.exec("DELETE FROM "+table+"_fts WHERE "+cols[0]+"=?", key)
	s.exec("INSERT INTO "+table+"_fts SELECT id,"+strings.Join(cols[1:], ",")+" FROM "+table+" WHERE id=?", key)
}
func (s *store) indexed(table, prefix, sid string, data Object) string {
	key := s.record(table, prefix, sid, data)
	s.index(table, key)
	return key
}

var terms = regexp.MustCompile(`[\pL\pN_]{2,}`)

func (s *store) search(text, kinds, scope string, limit int) []Object {
	words := terms.FindAllString(text, 16)
	result := []Object{}
	if len(words) == 0 {
		return result
	}
	q := "\"" + strings.Join(words, "\" OR \"") + "\""
	for table, spec := range indexFields {
		if kinds != "" && !contains(table, strings.ReplaceAll(kinds, ",", " ")) {
			continue
		}
		cond := "1"
		if scope != "" {
			cond = scope
		}
		if table == "observations" {
			cond += " AND is_heldout=0"
		}
		rows := s.all(fmt.Sprintf("SELECT t.*, f.rank AS score FROM %s t JOIN %s_fts f ON t.id=f.%s WHERE %s_fts MATCH ? AND %s ORDER BY rank LIMIT ?", table, table, strings.Fields(spec)[0], table, cond), q, limit)
		for _, r := range rows {
			r["kind"] = table
			result = append(result, r)
		}
	}
	slices.SortStableFunc(result, func(a, b Object) int {
		if number(a["score"]) < number(b["score"]) {
			return -1
		}
		if number(a["score"]) > number(b["score"]) {
			return 1
		}
		return strings.Compare(str(a["id"]), str(b["id"]))
	})
	return result[:min(limit, len(result))]
}

const mockSQL = `(coalesce(trigger,'')='mock' OR CASE WHEN json_valid(model_meta_json) THEN coalesce(json_extract(model_meta_json,'$.kind'),'')='mock' ELSE 0 END)`

func scopeSQL(table string, mock, synth bool) string {
	terms := []string{"1"}
	if !mock {
		terms = append(terms, "NOT "+mockSQL)
	}
	if !synth {
		terms = append(terms, "coalesce(mode,'')!='synthetic'")
	}
	cond := strings.Join(terms, " AND ")
	if table == "sessions" {
		return cond
	}
	sid := "session_id"
	switch table {
	case "experiment_runs":
		sid = "(SELECT session_id FROM experiments WHERE id=experiment_id)"
	case "question_events":
		sid = "(SELECT session_id FROM questions WHERE id=question_id)"
	case "observation_sources":
		return "observation_id IN (SELECT id FROM observations WHERE " + scopeSQL("observations", mock, synth) + ")"
	}
	cond = "(" + sid + " IS NULL OR " + sid + " IN (SELECT id FROM sessions WHERE " + cond + "))"
	if table == "observations" && !synth {
		cond += " AND world!='synthetic'"
	}
	return cond
}

const counted = "sessions steps observations questions theories predictions revisions actions surprises experiments experiment_runs episodes artifacts notes retrieval_log observation_sources question_events"

func (s *store) counts(sid string, mock, synth bool) Object {
	out := Object{}
	for _, table := range strings.Fields(counted) {
		if sid != "" {
			if contains(table, "sessions experiment_runs observation_sources question_events") {
				continue
			}
			out[table] = s.scalar("SELECT count(*) FROM "+table+" WHERE session_id=?", sid)
		} else {
			out[table] = s.scalar("SELECT count(*) FROM " + table + " WHERE " + scopeSQL(table, mock, synth))
		}
	}
	return out
}
