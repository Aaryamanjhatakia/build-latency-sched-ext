#!/bin/bash
# Live demo of build_latency for the video (run with sudo):
#
#   sudo bash scripts/demo.sh
#
# 1. Creates two cgroups: one for an interactive task, one for a build.
# 2. Loads build_latency with CPUs 0-1 reserved and borrowing on (-r 0x3 -b).
# 3. Runs the workload: the latency probe (wakes every 10 ms, works 1 ms) as the
#    interactive task, and repeated clean libbpf builds with make -j4 as the build.
#    Live counters show the scheduler classifying tasks, lending reserved CPUs to
#    the build (borrows) and taking them back for the probe (reclaims).
#    The build keeps going until you press Enter (at most MAX_S seconds).
# 4. Unloads the scheduler; Linux goes back to its default scheduler.
# Waits for Enter between steps; NOPAUSE=1 runs straight through (20 s workload).
set -u

ROOT=$(cd "$(dirname "$0")/.." && pwd)
SCHED=$ROOT/linux-source-7.0.0/tools/sched_ext/build/bin/scx_simple
PROBE=$ROOT/eval/latency_probe
LIBBPF=$ROOT/linux-source-7.0.0/tools/lib/bpf
JOBS=${JOBS:-4}
MAX_S=${MAX_S:-60}
SCX=/sys/kernel/sched_ext
FG=/sys/fs/cgroup/demo-foreground
BG=/sys/fs/cgroup/demo-build

B=$'\e[1m'; G=$'\e[32m'; Y=$'\e[33m'; C=$'\e[36m'; N=$'\e[0m'

die() { echo "ERROR: $*" >&2; exit 1; }
[ "$(id -u)" = 0 ] || die "run with sudo"
[ -x "$SCHED" ] || die "scheduler not built ($SCHED); run scripts/setup.sh first"
[ -x "$PROBE" ] || die "probe not built ($PROBE); run scripts/setup.sh first"
[ "$(cat $SCX/state)" = disabled ] || die "a sched_ext scheduler is already attached ($(cat $SCX/state))"

OUT=$(mktemp -d /tmp/build-latency-demo.XXXXXX)
LOG=$OUT/scheduler.txt
SCHED_PID="" PROBE_PID="" BUILD_PID=""
INTERACTIVE=0
[ -t 0 ] && [ "${NOPAUSE:-0}" != 1 ] && INTERACTIVE=1

stop_build() {
	if [ -n "$BUILD_PID" ]; then
		kill -KILL -- "-$BUILD_PID" 2>/dev/null
		wait "$BUILD_PID" 2>/dev/null
		BUILD_PID=""
	fi
}
stop_probe() {
	if [ -n "$PROBE_PID" ]; then
		kill -TERM "$PROBE_PID" 2>/dev/null
		wait "$PROBE_PID" 2>/dev/null
		PROBE_PID=""
	fi
}
cleanup() {
	stop_build
	stop_probe
	if [ -n "$SCHED_PID" ]; then
		kill -INT "$SCHED_PID" 2>/dev/null
		wait "$SCHED_PID" 2>/dev/null
	fi
	rmdir "$FG" "$BG" 2>/dev/null
	rm -rf "$OUT/work"
}
trap cleanup EXIT
trap 'echo; echo "Stopped."; exit 130' INT TERM

pause() { [ "$INTERACTIVE" = 1 ] && read -r -p "${Y}  [press Enter to continue]${N} " _; }
banner() { echo; echo "${B}${C}=== $* ===${N}"; }

# Value of counter $1 from the loader's last stats line; per-CPU counters give "cpu0,cpu1,..".
field() { tail -n 1 "$LOG" 2>/dev/null | tr ' ' '\n' | awk -F= -v k="$1" '$1 == k { print $2; f = 1 } END { if (!f) print 0 }'; }
# Sum of a per-CPU counter over the reserved CPUs 0 and 1.
sum01() { field "$1" | awk -F, '{ print $1 + $2 }'; }

banner "1/4  Setup"
. /etc/os-release
echo "  System:  $PRETTY_NAME, Linux $(uname -r)"
echo "  Machine: $(cat /sys/class/dmi/id/product_name 2>/dev/null || echo unknown) VM, $(nproc) vCPUs, $(free -h | awk '/^Mem:/ { print $2 }') RAM"
echo "  Host CPU: $(awk -F': ' '/^model name/ { print $2; exit }' /proc/cpuinfo)"
echo "  sched_ext: $([ -d $SCX ] && echo "available (state: $(cat $SCX/state))" || echo missing)"
mkdir -p "$FG" "$BG"
echo "  Interactive task cgroup: $FG"
echo "  Build cgroup:            $BG"
echo "  Warming up the file cache with one build..."
mkdir -p "$OUT/work/warmup"
make -s -C "$LIBBPF" -j"$JOBS" OUTPUT="$OUT/work/warmup/" >/dev/null 2>&1 || die "warm-up build failed"
rm -rf "$OUT/work/warmup"
echo "  Ready."
pause

banner "2/4  Load build_latency (CPUs 0-1 reserved, borrowing on)"
echo "  Before: ${G}/sys/kernel/sched_ext/state = $(cat $SCX/state)${N}"
"$SCHED" -F "$FG" -B "$BG" -r 0x3 -b >"$LOG" 2>&1 &
SCHED_PID=$!
for _ in $(seq 100); do
	[ "$(cat $SCX/state)" = enabled ] && [ "$(cat $SCX/root/ops 2>/dev/null)" = build_latency ] && break
	kill -0 "$SCHED_PID" 2>/dev/null || die "scheduler exited; see $LOG"
	sleep 0.1
done
echo "  Command: scx_simple -F $FG -B $BG -r 0x3 -b"
echo "  After:  ${G}/sys/kernel/sched_ext/state    = $(cat $SCX/state)${N}"
echo "          ${G}/sys/kernel/sched_ext/root/ops = $(cat $SCX/root/ops)${N}"
pause

banner "3/4  Run the workload under build_latency"
sh -c 'echo $$ > "$1/cgroup.procs"; shift; exec "$@"' sh "$FG" \
	"$PROBE" -p 10000 -w 1000 >"$OUT/probe.txt" &
PROBE_PID=$!
echo "  Interactive task started: probe wakes every 10 ms and works for 1 ms."
setsid sh -c 'echo $$ > "$1/cgroup.procs"; i=0
	while :; do
		i=$((i + 1)); mkdir -p "$2/$i"
		make -s -C "$3" -j"$4" OUTPUT="$2/$i/" >/dev/null 2>&1 || exit 1
		rm -rf "$2/$i"
	done' sh "$BG" "$OUT/work" "$LIBBPF" "$JOBS" &
BUILD_PID=$!
echo "  Build started: libbpf, make -j$JOBS, rebuilt from scratch over and over."
[ "$INTERACTIVE" = 1 ] && echo "  ${Y}Press Enter to stop the workload.${N}"
echo
s=0
limit=$MAX_S
[ "$INTERACTIVE" = 1 ] || limit=20
while [ "$s" -lt "$limit" ]; do
	if [ "$INTERACTIVE" = 1 ]; then
		read -r -s -t 1 _ && break
	else
		sleep 1
	fi
	s=$((s + 1))
	kill -0 "$BUILD_PID" 2>/dev/null || die "build stopped unexpectedly"
	printf "\r  %3ds   tasks run: foreground %-7s build %-8s ${B}borrows on CPUs 0-1: %-7s reclaims: %-6s${N}" \
		"$s" "$(field foreground_runs)" "$(field build_runs)" "$(sum01 borrow_runs)" "$(sum01 reclaim)"
done
echo
stop_build
stop_probe
echo "  Workload stopped."
echo "  Borrows by CPU (0,1,2,3):  $(field borrow_runs)   <- only the reserved CPUs are ever borrowed"
echo "  Reclaims by CPU (0,1,2,3): $(field reclaim)"
pause

banner "4/4  Unload build_latency"
kill -INT "$SCHED_PID"
wait "$SCHED_PID" 2>/dev/null
SCHED_PID=""
for _ in $(seq 100); do [ "$(cat $SCX/state)" = disabled ] && break; sleep 0.1; done
echo "  ${G}/sys/kernel/sched_ext/state = $(cat $SCX/state)${N}   (Linux is back on its default scheduler)"
echo "  Scheduler output saved in: $LOG"
