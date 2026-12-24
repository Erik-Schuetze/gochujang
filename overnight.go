package main

import (
	"context"
	"errors"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"syscall"
	"time"

	"golang.org/x/sys/unix"
)

const nightHelp = `Usage: gochujang overnight [start|foreground|stop|status|tail]

Run bounded sessions, shutting down the model server started by each session.
Automatic publication is disabled. Start (the default) detaches and writes
state/logs/overnight.log. Stop leaves STOP set. Use gochujang resume to clear it.

GOCHUJANG_NIGHT_MODE          open (also synthetic, wander or free)
GOCHUJANG_NIGHT_MAX_TURNS     8 (1-100)
GOCHUJANG_NIGHT_SLEEP_S       1800 (0-86400)
GOCHUJANG_NIGHT_MAX_SESSIONS  8 (1-1000)`

type nightSettings struct {
	mode                   string
	turns, delay, sessions int
}

func nightConfig() nightSettings {
	read := func(name string, fallback, low, high int) int {
		raw := first(os.Getenv("GOCHUJANG_NIGHT_"+name), str(fallback))
		n, err := strconv.Atoi(raw)
		require(err == nil && len(raw) <= 6 && strings.Trim(raw, "0123456789") == "" && n >= low && n <= high, "GOCHUJANG_NIGHT_%s must be between %d and %d", name, low, high)
		return n
	}
	mode := first(os.Getenv("GOCHUJANG_NIGHT_MODE"), "open")
	require(contains(mode, "open free synthetic wander"), "invalid GOCHUJANG_NIGHT_MODE")
	return nightSettings{mode, read("MAX_TURNS", 8, 1, 100), read("SLEEP_S", 1800, 0, 86400), read("MAX_SESSIONS", 8, 1, 1000)}
}
func (n nightSettings) String() string {
	return fmt.Sprintf("MODE=%s\nMAX_TURNS=%d\nSLEEP=%d\nMAX_SESSIONS=%d\n", n.mode, n.turns, n.delay, n.sessions)
}
func (a *app) lockHeld(name string) bool {
	f, e := os.OpenFile(a.state("locks/"+name+".lock"), os.O_RDONLY|syscall.O_NOFOLLOW|syscall.O_NONBLOCK, 0)
	if errors.Is(e, os.ErrNotExist) {
		return false
	}
	check(e)
	defer f.Close()
	regular(f)
	e = syscall.Flock(int(f.Fd()), syscall.LOCK_EX|syscall.LOCK_NB)
	if errors.Is(e, syscall.EWOULDBLOCK) {
		return true
	}
	check(e)
	return false
}

// Both the process start time and its command line must match. Never
// signal a process solely because its PID appeared in a previous run.
func (a *app) nightPID() int {
	file := a.state("overnight.pid")
	conf := a.state("overnight.conf")
	if !a.lockHeld("overnight") || !exists(file) || !exists(conf) {
		return 0
	}
	pid := integer(strings.TrimSpace(string(safeRead(file, 32))))
	if pid <= 1 {
		return 0
	}
	ticks, argv := procInfo(pid)
	if ticks == 0 || len(argv) < 3 || argv[len(argv)-2] != "overnight" || !contains(argv[len(argv)-1], "foreground _loop") {
		return 0
	}
	settings := string(safeRead(conf, 1024))
	if !strings.HasSuffix(settings, fmt.Sprintf("PID=%d\nSTART_TICKS=%d\n", pid, ticks)) {
		return 0
	}
	return pid
}

func (a *app) nightLoop(ctx context.Context, n nightSettings) int {
	defer lock(a.state("locks/overnight.lock"))()
	require(!a.lockHeld("session"), "session already running")
	check(os.Setenv("GOCHUJANG_PUBLISH_DISABLE_TRIGGER", "1"))
	pid := os.Getpid()
	ticks, _ := procInfo(pid)
	require(ticks != 0, "cannot verify overnight runner")
	file := a.state("overnight.pid")
	atomic(a.state("overnight.conf"), []byte(n.String()+fmt.Sprintf("PID=%d\nSTART_TICKS=%d\n", pid, ticks)))
	atomic(file, []byte(str(pid)+"\n"))
	defer os.Remove(file)
	log := func(format string, args ...any) { fmt.Println(now(), fmt.Sprintf(format, args...)) }
	log("overnight started pid=%d mode=%s", pid, n.mode)
	defer log("overnight finished pid=%d", pid)
	for i := 1; i <= n.sessions && ctx.Err() == nil && a.stopped() == ""; i++ {
		log("session %d/%d starting", i, n.sessions)
		code := 1
		if e := attempt(func() {
			code = command(ctx, []string{"--root", a.root, "run", "--once", "--mode", n.mode, "--max-turns", str(n.turns)})
		}); e != nil {
			log("session failed: %v", e)
		}
		log("session %d/%d finished rc=%d", i, n.sessions, code)
		if i == n.sessions || ctx.Err() != nil || a.stopped() != "" {
			break
		}
		end := time.Now().Add(time.Duration(n.delay) * time.Second)
		for time.Now().Before(end) && a.stopped() == "" {
			select {
			case <-ctx.Done():
				return 130
			case <-time.After(min(time.Until(end), time.Second)):
			}
		}
	}
	return 0
}

func (a *app) nightStart(ctx context.Context) int {
	nightConfig()
	defer lock(a.state("locks/overnight-start.lock"))()
	require(a.stopped() == "", "STOP or PAUSE present, run gochujang resume first")
	require(!a.lockHeld("overnight") && !a.lockHeld("session"), "overnight runner or session already active")
	path := a.state("logs/overnight.log")
	dir(filepath.Dir(path))
	log := must(os.OpenFile(path, os.O_CREATE|os.O_WRONLY|os.O_APPEND|syscall.O_NOFOLLOW|syscall.O_NONBLOCK, 0600))
	defer log.Close()
	regular(log)
	cmd := exec.Command(must(os.Executable()), "--root", a.root, "overnight", "_loop")
	cmd.Stdout, cmd.Stderr = log, log
	cmd.SysProcAttr = &syscall.SysProcAttr{Setsid: true}
	check(cmd.Start())
	defer cmd.Process.Release()
	for range 50 {
		if a.nightPID() == cmd.Process.Pid {
			fmt.Printf("Overnight runner started (pid %d)\nLog %s\n", cmd.Process.Pid, path)
			return 0
		}
		if ticks, _ := procInfo(cmd.Process.Pid); ticks == 0 {
			break
		}
		select {
		case <-ctx.Done():
			check(ctx.Err())
		case <-time.After(100 * time.Millisecond):
		}
	}
	require(false, "could not confirm startup, see %s", path)
	return 1
}
func (a *app) nightStop(ctx context.Context) {
	if !a.lockHeld("overnight") {
		fmt.Println("Overnight runner is idle.")
		return
	}
	defer lock(a.state("locks/overnight-start.lock"))()
	pid := a.nightPID()
	require(pid > 1, "cannot verify overnight runner")
	fd := must(unix.PidfdOpen(pid, 0))
	defer unix.Close(fd)
	require(a.nightPID() == pid, "overnight runner changed")
	atomic(a.state("PAUSE"), []byte(now()))
	// PAUSE is cooperative. A long model request can also be cancelled via
	// the worker's signal context. The pidfd stays bound to this worker.
	poll := []unix.PollFd{{Fd: int32(fd), Events: unix.POLLIN}}
	for i := 0; i <= 105; i++ {
		check(ctx.Err())
		n, err := unix.Poll(poll, 1000)
		if errors.Is(err, syscall.EINTR) {
			continue
		}
		check(err)
		if n > 0 {
			break
		}
		if i == 89 {
			check(unix.PidfdSendSignal(fd, syscall.SIGTERM, nil, 0))
		}
		if i == 105 {
			check(unix.PidfdSendSignal(fd, syscall.SIGKILL, nil, 0))
		}
	}
	atomic(a.state("STOP"), []byte(now()))
	defer lock(a.state("locks/server.lock"))()
	a.stopServer(false)
	fmt.Println("Stopped. Use gochujang resume before restarting.")
}

func (a *app) nightLog(ctx context.Context, follow bool) {
	path := a.state("logs/overnight.log")
	if !exists(path) && !follow {
		return
	}
	f := must(os.OpenFile(path, os.O_RDONLY|syscall.O_NOFOLLOW|syscall.O_NONBLOCK, 0))
	defer f.Close()
	size := regular(f).Size()
	must(f.Seek(max(0, size-(128<<10)), io.SeekStart))
	b := must(io.ReadAll(io.LimitReader(f, 128<<10)))
	lines := strings.Split(strings.TrimSuffix(string(b), "\n"), "\n")
	count := 10
	if follow {
		count = 20
	}
	for _, line := range lines[max(0, len(lines)-count):] {
		fmt.Println(line)
	}
	for follow {
		must(io.Copy(os.Stdout, f))
		select {
		case <-ctx.Done():
			return
		case <-time.After(time.Second):
		}
	}
}
func (a *app) overnight(ctx context.Context, args []string) int {
	require(len(args) <= 1, "expected one overnight command")
	action := "start"
	if len(args) == 1 {
		action = args[0]
	}
	switch action {
	case "help", "--help", "-h":
		fmt.Println(nightHelp)
	case "start":
		return a.nightStart(ctx)
	case "foreground", "_loop":
		return a.nightLoop(ctx, nightConfig())
	case "stop":
		a.nightStop(ctx)
	case "status":
		pid := a.nightPID()
		if pid != 0 {
			fmt.Printf("running (pid %d)\n%s", pid, safeRead(a.state("overnight.conf"), 1024))
		} else {
			fmt.Println("not running")
			fmt.Print(nightConfig().String())
		}
		fmt.Printf("session lock held=%t STOP=%t PAUSE=%t\nLog %s\n", a.lockHeld("session"), exists(a.state("STOP")), exists(a.state("PAUSE")), a.state("logs/overnight.log"))
		a.nightLog(ctx, false)
	case "tail":
		a.nightLog(ctx, true)
	default:
		fmt.Fprintln(os.Stderr, nightHelp)
		return 2
	}
	return 0
}
