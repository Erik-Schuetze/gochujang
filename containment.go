package main

import (
	"context"
	"fmt"
	"math"
	"os"
	"os/exec"
	"strings"
	"sync"
	"syscall"
	"time"
)

func timeoutFor(input Object, fallback float64) float64 {
	v, ok := input["timeout_s"]
	if !ok || v == nil {
		return fallback
	}
	t := number(v)
	require(t > 0, "timeout_s must be a positive finite number")
	return t
}

func effectiveLimits(cfg Object, timeout float64) Object {
	require(timeout > 0 && !math.IsNaN(timeout) && !math.IsInf(timeout, 0), "timeout_s must be a positive finite number")
	wall := min(timeout, number(cfg["wall_s"]), number(cfg["wall_hard_s"]))
	memory, tasks, size := integer(cfg["memory_mib"]), integer(cfg["tasks"]), integer(cfg["fsize_mib"])
	cpus := max(.1, number(cfg["cpus"]))
	require(memory >= 16 && memory <= 1<<30 && tasks >= 2 && size >= 1 && size <= 1<<30 && wall > 0, "invalid sandbox limits")
	cpu := integer(cfg["cpu_hard_s"])
	if cpu <= 0 {
		cpu = int(math.Ceil(cpus*wall)) + 5
	}
	return Object{"memory_mib": memory, "memory_bytes": memory << 20, "tasks": tasks, "cpus": cpus, "cpu_seconds": cpu, "cpu_hard_seconds": cpu + 1, "wall_s": wall, "fsize_mib": size, "fsize_bytes": size << 20}
}

// prlimit runs after namespace setup, so NPROC is applied in the guest.
// Its exec form will not start the requested program if any setrlimit fails.
func limitedArgv(limits Object, command []string) []string {
	info := must(os.Stat("/usr/bin/prlimit"))
	require(info.Mode().IsRegular() && info.Mode()&0111 != 0, "sandbox requires util-linux prlimit")
	argv := []string{"/usr/bin/prlimit", "--core=0", "--fsize=" + str(limits["fsize_bytes"]), "--as=" + str(limits["memory_bytes"]), "--nproc=" + str(limits["tasks"]), "--cpu=" + str(limits["cpu_seconds"]) + ":" + str(limits["cpu_hard_seconds"]), "--"}
	return append(argv, command...)
}
func scopeArgs(unit string, limits Object, command []string) []string {
	args := []string{"systemd-run", "--user", "--scope", "--quiet", "--unit=" + unit}
	for _, property := range []string{"MemoryMax=" + str(limits["memory_bytes"]), "MemorySwapMax=0", "TasksMax=" + str(limits["tasks"]), fmt.Sprintf("CPUQuota=%.0f%%", number(limits["cpus"])*100), "KillMode=control-group", "TimeoutStopSec=2s"} {
		args = append(args, "--property", property)
	}
	return append(append(args, "--"), command...)
}

var scopeAvailable = sync.OnceValue(func() bool {
	if _, err := exec.LookPath("systemctl"); err != nil {
		return false
	}
	ctx, cancel := context.WithTimeout(context.Background(), 8*time.Second)
	defer cancel()
	args := scopeArgs(id("gochujang-probe"), Object{"memory_bytes": 64 << 20, "tasks": 16, "cpus": 1}, []string{"/usr/bin/true"})
	return exec.CommandContext(ctx, args[0], args[1:]...).Run() == nil
})

func scopeControl(unit string, argv ...string) string {
	if unit == "" {
		return ""
	}
	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
	defer cancel()
	cmd := exec.CommandContext(ctx, "systemctl", append(append([]string{"--user"}, argv...), unit+".scope")...)
	out, _ := cmd.Output()
	return strings.TrimSpace(string(out))
}
func limitHit(code int, timeout, disk bool, scopeResult, text string) any {
	text = strings.ToLower(text)
	switch {
	case disk:
		return "disk"
	case timeout:
		return "wall_timeout"
	case code == 128+int(syscall.SIGXCPU) || code == -int(syscall.SIGXCPU):
		return "cpu"
	case code == 128+int(syscall.SIGXFSZ) || code == -int(syscall.SIGXFSZ):
		return "file_size"
	case scopeResult == "oom-kill" || code != 0 && (strings.Contains(text, "memoryerror") || strings.Contains(text, "cannot allocate memory") || strings.Contains(text, "out of memory")):
		return "memory"
	case code != 0 && (strings.Contains(text, "resource temporarily unavailable") || strings.Contains(text, "can't start new thread") || strings.Contains(text, "cannot fork")):
		return "tasks"
	}
	return nil
}
