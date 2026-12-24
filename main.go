package main

import (
	"context"
	"flag"
	"fmt"
	"math"
	"os"
	"os/signal"
	"path/filepath"
	"strings"
	"syscall"
	"time"
)

const usage = `Usage: gochujang [--root DIR] COMMAND [OPTIONS]

  init  doctor  config  eval synthetic  probe  serve  stop  pause  resume
  run [--mock] [--once | --batch N | --loop] [--mode open|free|wander|synthetic]
  status  watch  trail  journal  recover  memory QUERY  research TABLE
  artifacts [list|show ID|verify|curate]  titles  free-report  free-pilot
  api  publish  overnight

Run a command with --help for its options.`

func main() {
	ctx, cancel := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	code := 0
	if err := attempt(func() { code = command(ctx, os.Args[1:]) }); err != nil {
		if err == flag.ErrHelp {
			code = 0
		} else {
			fmt.Fprintln(os.Stderr, "gochujang:", err)
			code = 1
		}
	}
	if ctx.Err() != nil {
		code = 130
	}
	cancel()
	os.Exit(code)
}
func command(ctx context.Context, args []string) int {
	root := ""
	for i := 0; i < len(args); {
		if args[i] == "--root" {
			require(i+1 < len(args), "root directory required")
			root = args[i+1]
			args = append(args[:i], args[i+2:]...)
		} else if strings.HasPrefix(args[i], "--root=") {
			root = strings.TrimPrefix(args[i], "--root=")
			args = append(args[:i], args[i+1:]...)
		} else {
			i++
		}
	}
	if len(args) == 0 || contains(args[0], "help -h --help") {
		fmt.Println(usage)
		return 0
	}
	name, args := args[0], args[1:]
	if name == "--version" {
		fmt.Println("gochujang 0.1.0", revision())
		return 0
	}
	f := flag.NewFlagSet(name, flag.ContinueOnError)
	a := load(root)
	switch name {
	case "api":
		h := &api{app: a}
		f.StringVar(&h.host, "host", "", "bind address")
		f.IntVar(&h.port, "port", -1, "listen port")
		f.StringVar(&h.mode, "mode", "", "live or replica")
		f.StringVar(&h.replica, "replica-root", "", "replica directory")
		f.IntVar(&h.syncStale, "sync-stale-seconds", -1, "maximum snapshot age")
		f.StringVar(&h.tokenPath, "token-file", "", "private API token file")
		f.Var(&h.networks, "allow-network", "allowed CIDR (repeatable)")
		f.Var(&h.origins, "cors-origin", "allowed browser origin (repeatable)")
		f.BoolVar(&h.quiet, "no-request-log", false, "disable access logging")
		f.String("log-level", "INFO", "logging level")
		f.BoolVar(&h.initToken, "init-token", false, "create an API token")
		f.BoolVar(&h.force, "force", false, "replace existing API token")
		f.BoolVar(&h.checkOnly, "check", false, "validate database and settings")
		f.BoolVar(&h.printConfig, "print-config", false, "show public settings")
		version := f.Bool("version", false, "show API version")
		check(f.Parse(args))
		require(f.NArg() == 0, "unexpected arguments")
		if *version {
			fmt.Println("0.1.0")
			return 0
		}
		h.serve(ctx)
		return 0
	case "publish":
		p := publisher{}
		f.BoolVar(&p.status, "status", false, "inspect local state")
		f.BoolVar(&p.dry, "dry-run", false, "validate without upload")
		f.BoolVar(&p.force, "force", false, "abandon pending generation")
		f.StringVar(&p.url, "url", "", "ingest base URL")
		f.StringVar(&p.tokenFile, "token-file", "", "private ingest token file")
		f.StringVar(&p.addr, "connect-addr", "", "override TCP host:port")
		f.StringVar(&p.trigger, "trigger", "manual", "trigger label")
		f.IntVar(&p.attempts, "attempts", 0, "attempts per request")
		f.Float64Var(&p.timeout, "timeout", 0, "request timeout in seconds")
		check(f.Parse(args))
		require(f.NArg() == 0, "unexpected arguments")
		printJSON(a.publish(ctx, p))
		return 0
	case "run":
		o := options{}
		f.StringVar(&o.mode, "mode", "open", "open, free, synthetic or wander")
		f.StringVar(&o.framing, "free-context", "", "standard or minimal")
		f.StringVar(&o.profile, "free-tools", "", "generic, local or local_memory (habitats default to local)")
		f.StringVar(&o.social, "social", "", "private, shared or replay")
		f.StringVar(&o.habitat, "habitat", "", "empty, shelf or field")
		f.StringVar(&o.background, "background", "", "live, immediate or delayed")
		f.BoolVar(&o.history, "history", false, "track file history")
		f.BoolVar(&o.keep, "keep-server", false, "leave owned server running")
		f.BoolVar(&o.attach, "attach", false, "use existing server")
		f.BoolVar(&o.mock, "mock", false, "scripted session")
		f.BoolVar(&o.loop, "loop", false, "repeat until interrupted")
		f.IntVar(&o.batch, "batch", 0, "number of sessions")
		f.IntVar(&o.maxTurns, "max-turns", 0, "model turn limit")
		f.Float64Var(&o.interval, "interval", 0, "seconds between sessions")
		once := f.Bool("once", false, "run one session")
		check(f.Parse(args))
		f.Visit(func(v *flag.Flag) {
			if contains(v.Name, "batch max-turns") {
				require(integer(v.Value.String()) > 0, "positive integer required")
			}
		})
		require(f.NArg() == 0 && !(*once && (o.batch > 0 || o.loop)) && !math.IsNaN(o.interval) && !math.IsInf(o.interval, 0), "invalid run options")
		a.validate(&o)
		if o.habitat != "" || o.mode == "free" && o.framing == "minimal" {
			a.config["workspace"] = Object{"scaffold": false}
		}
		a.setup()
		defer a.close()
		return a.run(ctx, o)
	case "overnight":
		return a.overnight(ctx, args)
	case "free-pilot":
		return a.pilot(ctx, args)
	case "free-report":
		split := f.Bool("by-window", false, "group by invocation")
		check(f.Parse(args))
		if !exists(a.state("gochujang.db")) {
			printJSON(Object{"groups": []any{}, "unclassified": 0})
			return 0
		}
		db := openStore(a.state("gochujang.db"), "ro")
		defer db.close()
		printJSON(db.freeReport(*split))
		return 0
	case "config":
		printJSON(a.config)
		return 0
	case "eval":
		if len(args) > 0 && args[0] == "synthetic" {
			args = append(args[1:], "synthetic")
		}
		seed := f.Int("seed", 20261203, "calibration seed")
		check(f.Parse(args))
		require(f.Arg(0) == "synthetic", "expected eval synthetic")
		result := calibration(*seed)
		printJSON(result)
		if !yes(result["c1_heldout_improvement"]) || !yes(result["c2_beats_shuffled_control"]) {
			return 1
		}
		return 0
	case "promote":
		fmt.Fprintln(os.Stderr, "Strategy promotion is unavailable before M3")
		return 2
	}
	require(contains(name, "init doctor serve probe stop pause resume status watch trail journal memory research recover artifacts titles"), "unknown command %q", name)
	position := []string{}
	for len(args) > 0 && !strings.HasPrefix(args[0], "-") {
		position = append(position, args[0])
		args = args[1:]
	}
	jsonOut := f.Bool("json", false, "JSON output")
	file := f.Bool("file", false, "read saved export")
	limit := f.Int("limit", 0, "maximum rows")
	sessionID := f.String("session", "", "session ID")
	force := f.Bool("force", false, "force termination of an owned server")
	attach := f.Bool("attach", false, "attach to local server")
	keep := f.Bool("keep", false, "keep owned server running")
	noNet := f.Bool("no-network", false, "skip search check")
	noSandbox := f.Bool("no-sandbox", false, "skip sandbox check")
	interval := f.Float64("interval", 2, "refresh seconds")
	status := f.String("status", "all", "curation filter")
	recoverFiles := f.Bool("recover", false, "recover missing blobs")
	cap := f.Int("max-bytes", 65536, "preview bytes")
	check(f.Parse(args))
	position = append(position, f.Args()...)
	require(*limit >= 0 && *cap >= 0 && *interval > 0, "invalid limit")
	position = append(position, "", "")
	a.setup()
	defer a.close()
	switch name {
	case "init":
		integrity := a.scalar("PRAGMA integrity_check")
		printJSON(Object{"ok": integrity == "ok", "db": a.state("gochujang.db"), "root": a.root, "schema_version": 2, "integrity": integrity})
		if integrity != "ok" {
			return 1
		}
	case "doctor":
		report := a.doctor(!*noNet, !*noSandbox)
		if *jsonOut {
			printJSON(report)
		} else {
			fmt.Println("gochujang doctor —", map[bool]string{true: "OK", false: "FAILED"}[yes(report["ok"])])
			for _, c := range report["checks"].([]Object) {
				mark := "ok"
				if !yes(c["ok"]) {
					mark = map[bool]string{true: "FAIL", false: "warn"}[yes(c["required"])]
				}
				fmt.Printf("  [%-4s] %s: %v\n", mark, c["name"], c["detail"])
			}
		}
		if !yes(report["ok"]) {
			return 1
		}
	case "pause", "stop":
		flag := "PAUSE"
		if name == "stop" {
			flag = "STOP"
		}
		atomic(a.state(flag), []byte(now()+"\n"))
		if name == "stop" {
			defer lock(a.state("locks/server.lock"))()
			printJSON(Object{"stop_flag": "set", "server": a.stopServer(*force)})
		} else {
			fmt.Println("paused (takes effect between steps; remove with `gochujang resume`)")
		}
	case "resume":
		for _, flag := range []string{"PAUSE", "STOP"} {
			if exists(a.state(flag)) {
				check(os.Remove(a.state(flag)))
			}
		}
		fmt.Println("resumed")
	case "probe", "serve":
		started := a.startServer(ctx, *attach)
		if name == "serve" {
			rec := a.serverRecord()
			if *attach || yes(a.section("server")["attach"]) {
				printJSON(rec)
			} else {
				result := Object{"started": started, "meta": rec}
				if !started {
					result["reason"] = "already running"
				}
				printJSON(result)
			}
			return 0
		}
		if started && !*keep {
			defer a.stopServer(false)
		}
		result := a.probe(ctx)
		tests := result["tests"].(map[string]Object)
		called := func(label, key string) bool { calls, _ := tests[label][key].([]Object); return len(calls) > 0 }
		printJSON(Object{"ok": true, "native_tool_calls": called("native_tool", "tool_calls"), "forced_tool_calls": called("forced_tool", "tool_calls"), "xml_fallback": called("xml_fallback", "fallback_parsed"), "docs": "docs/MODEL_CAPABILITIES.md", "state": "state/probe.json"})
	case "status", "watch":
		for {
			if *file && exists(a.state("status.json")) {
				fmt.Println(string(safeRead(a.state("status.json"), 4<<20)))
			} else {
				doc := view{a.store, false, false}.status(nil, "idle")
				doc["model"] = a.modelStatus()
				if *jsonOut {
					printJSON(doc)
				} else {
					fmt.Print(statusMarkdown(doc))
				}
			}
			if name != "watch" {
				break
			}
			select {
			case <-ctx.Done():
				return 130
			case <-time.After(seconds(*interval)):
			}
		}
	case "trail", "research":
		table := "episodes"
		if name == "research" {
			table = position[0]
			require(contains(table, "questions theories experiments predictions"), "invalid research resource")
		}
		if *limit == 0 {
			*limit = 10
		}
		printJSON(a.all("SELECT * FROM "+table+" ORDER BY rowid DESC LIMIT ?", *limit))
	case "journal":
		if *file && exists(a.state("status.json")) {
			fmt.Print(string(safeRead(a.state("journal.md"), 16<<20)))
		} else {
			fmt.Print(a.journal(*sessionID, false))
		}
	case "memory":
		require(position[0] != "", "memory query required")
		if *limit == 0 {
			*limit = 8
		}
		printJSON(a.search(position[0], "", "", *limit))
	case "recover":
		a.recoverCheckpoint(*sessionID)
	case "titles", "artifacts":
		if name == "titles" || position[0] == "curate" {
			printJSON(a.curate(ctx, name == "titles", *limit))
		} else {
			return a.artifacts(first(position[0], "list"), position[1], *status, *limit, *cap, *recoverFiles)
		}
	}
	return 0
}
func (a *app) recoverCheckpoint(key string) {
	if key == "" {
		key = str(a.scalar("SELECT id FROM sessions ORDER BY rowid DESC LIMIT 1"))
	}
	row := a.one("SELECT detail_json FROM steps WHERE session_id=? AND kind='checkpoint' ORDER BY n DESC LIMIT 1", key)
	d := obj(decode(str(row["detail_json"])))
	args := obj(decode(str(d["args"])))
	needed(args, "title summary")
	require(a.scalar("SELECT 1 FROM episodes WHERE session_id=? AND title=?", key, args["title"]) == nil, "checkpoint already recorded")
	s := session{app: a, sid: key}
	printJSON(s.research("checkpoint", args))
}
func (a *app) artifacts(action, k, status string, limit, cap int, recoverFiles bool) int {
	require(contains(action, "show list verify"), "unknown artifact action")
	decisions := obj(readObject(a.state("artifact-curation.json"))["decisions"])
	rows := []Object{}
	bad := 0
	if action == "list" && limit == 0 {
		limit = 20
	}
	for _, r := range a.all("SELECT * FROM artifacts ORDER BY rowid DESC") {
		if action == "show" && r["id"] != k {
			continue
		}
		d := obj(decisions[str(r["id"])])
		state := "uncurated"
		if d != nil {
			state = str(d["recommendation"])
			if d["sha256"] != r["hash"] {
				state = "stale"
			}
		}
		if status != "all" && status != state {
			continue
		}
		r["curation"] = d
		r["status"] = state
		if action != "list" {
			err := attempt(func() {
				if recoverFiles {
					a.recoverBlob(r)
				}
				b := verified(a.blob(str(r["hash"])), r, 200<<20)
				if action == "show" {
					r["preview"] = clip(string(b), cap)
					r["truncated"] = len(b) > cap
					r["public"] = eligible(r, d) && passive(r, b) != ""
				}
			})
			r["verified"] = err == nil
			if err != nil {
				bad++
				r["error"] = err.Error()
			}
		}
		rows = append(rows, r)
		if limit > 0 && len(rows) >= limit {
			break
		}
	}
	if action == "show" {
		require(len(rows) == 1, "unknown artifact")
		printJSON(rows[0])
	} else {
		printJSON(Object{"items": rows, "count": len(rows), "errors": bad})
	}
	if bad > 0 {
		return 2
	}
	return 0
}
func (a *app) run(ctx context.Context, o options) int {
	started := false
	defer func() {
		if started && !o.keep {
			a.stopServer(false)
		}
	}()
	o.window = id("W")
	code := 0
	for i := 1; o.loop || i <= max(1, o.batch); i++ {
		if ctx.Err() != nil {
			return 130
		}
		if a.stopped() != "" {
			if i == 1 {
				return 2
			}
			fmt.Fprintln(os.Stderr, "run: stop or pause flag present; no further sessions")
			break
		}
		if !o.mock {
			attached := o.attach || yes(a.section("server")["attach"])
			if i == 1 || !a.healthy() {
				require(i == 1 || !attached, "attached model server is no longer healthy")
				started = a.startServer(ctx, attached) || started
			} else if !attached {
				require(a.owned(a.serverRecord()), "model server identity changed")
			}
		}
		if o.loop {
			fmt.Fprintln(os.Stderr, "run: session", i)
		} else if o.batch > 1 {
			fmt.Fprintf(os.Stderr, "run: session %d/%d\n", i, o.batch)
		}
		o.index = i
		result := a.runOne(ctx, o)
		printJSON(result)
		if !contains(str(result["state"]), "finished completed") {
			code = 2
		}
		if !o.mock && o.mode != "synthetic" && yes(a.section("curation")["enabled"]) {
			for _, titles := range []bool{false, true} {
				_ = attempt(func() { a.curate(ctx, titles, 0) })
			}
		}
		a.triggerPublish()
		if !o.loop && i >= o.batch {
			break
		}
		end := time.Now().Add(seconds(o.interval))
		for time.Now().Before(end) && a.stopped() == "" {
			select {
			case <-ctx.Done():
				return 130
			case <-time.After(min(time.Until(end), time.Second)):
			}
		}
	}
	return code
}
func (a *app) pilot(ctx context.Context, args []string) int {
	f := flag.NewFlagSet("free-pilot", flag.ContinueOnError)
	design := f.String("design", "framing", "framing, effort or opening")
	blocks := f.Int("blocks", 3, "balanced blocks")
	seed := f.Int("order-seed", 23, "shuffle seed")
	effort := f.String("effort", "", "low or high")
	dest := f.String("run", "", "new private directory outside the checkout")
	check(f.Parse(args))
	require(*blocks > 0 && *blocks <= 10000 && contains(*design, "framing effort opening") && (*effort == "" || *design != "effort" && contains(*effort, "low high")), "invalid pilot design")
	cells := []Object{}
	level := first(*effort, "high")
	for _, x := range []string{"workspace", "laboratory"} {
		for _, scaffold := range []bool{false, true} {
			cells = append(cells, Object{"setting": x, "scaffold": scaffold, "effort": level})
		}
	}
	if *design == "effort" {
		cells = []Object{{"effort": "low", "setting": "workspace", "scaffold": false}, {"effort": "high", "setting": "workspace", "scaffold": false}}
	}
	if *design == "opening" {
		cells = nil
		for _, system := range []string{"previous", "free_time"} {
			for _, opening := range []string{"previous", "unattended"} {
				cells = append(cells, Object{"setting": "shelf", "scaffold": false, "effort": level, "system": system, "opening": opening})
			}
		}
	}
	rng := generator(*seed)
	plan := []Object{}
	for b := 1; b <= *blocks; b++ {
		pool := append([]Object{}, cells...)
		for n := len(pool); n > 0; n-- {
			j := n
			for j >= n {
				j = int(rng.next() >> bitsFor(n))
			}
			plan = append(plan, plus(pool[j], Object{"run": len(plan) + 1, "block": b}))
			pool[j] = pool[n-1]
		}
	}
	if *dest == "" {
		printJSON(plan)
		return 0
	}
	base := must(filepath.Abs(expand(*dest)))
	dir(filepath.Dir(base))
	base = filepath.Join(must(filepath.EvalSymlinks(filepath.Dir(base))), filepath.Base(base))
	require(!filepath.IsLocal(must(filepath.Rel(must(filepath.EvalSymlinks(a.root)), base))), "choose a new directory outside the checkout")
	check(os.Mkdir(base, 0700))
	save(filepath.Join(base, "plan.json"), plan)
	control := load(filepath.Join(base, "control"))
	control.config = a.config
	control.setup()
	defer control.close()
	if control.startServer(ctx, false) {
		defer control.stopServer(false)
	}
	log := must(os.OpenFile(filepath.Join(base, "results.jsonl"), os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0600))
	defer log.Close()
	for i, cell := range plan {
		if ctx.Err() != nil || exists(filepath.Join(base, "STOP")) {
			return 130
		}
		trial := load(filepath.Join(base, fmt.Sprintf("run-%03d", i+1)))
		trial.config = obj(decode(encode(a.config)))
		trial.config["workspace"] = fields(cell, "scaffold")
		trial.section("server")["reasoning_effort"] = cell["effort"]
		trial.section("web")["search_enabled"] = false
		trial.section("web")["fetch_enabled"] = false
		trial.section("discovery")["enabled"] = false
		trial.section("curation")["enabled"] = false
		opt := options{mode: "free", profile: "local", header: "minimal", history: true}
		if cell["setting"] == "shelf" {
			opt.habitat = "shelf"
			if cell["system"] == "previous" {
				atomic(trial.path("config/prompts/free-minimal.md"), []byte("There is no task or required output. Tools are optional.\nWorkspace files persist between sessions. A reply without a tool call ends this session.\n"))
			}
			if cell["opening"] == "previous" {
				opt.opening = "Session started."
			}
		} else {
			atomic(trial.path("config/prompts/free.md"), []byte("This is a "+str(cell["setting"])+".\nYou have free time. Do what you want with it. Tools are optional.\nA turn without a tool call ends this session.\n"))
		}
		trial.setup()
		r := trial.runOne(ctx, opt)
		record := obj(obj(decode(str(trial.need("sessions", r["session_id"])["config_json"])))["free_record"])
		trial.close()
		row := plus(plus(cell, r), record)
		_, e := fmt.Fprintln(log, encode(row))
		check(e)
		fmt.Println(encode(row))
		if contains(str(r["state"]), "model_error failed paused stopped") {
			return 2
		}
	}
	return 0
}
func bitsFor(n int) int {
	shift := 32
	for n > 0 {
		shift--
		n >>= 1
	}
	return shift
}
