#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0
"""Milestone 3 evaluation: foreground latency and build cost under four policies.

Configurations (all with the same probe and the same build):
  idle     probe alone, no build, no scheduler (the VM's own timer floor)
  eevdf    default Linux scheduler, no affinity
  static   default Linux scheduler, probe pinned to the reserved CPUs, build to
           the others (CPUs 0-1 and 2-3 with the default --reserve-mask 0x3)
  reserve  build_latency -r MASK (fixed reservation, milestone 1)
  borrow   build_latency -r MASK -b (reservation with borrowing, milestone 2)
  scx      build_latency attached with no reservation (control: the sched_ext
           policy alone; not run by default, select it with --configs)

The foreground probe (latency_probe) wakes every --period-us, does --work-us of
CPU work, and records wakeup lateness and deadline misses. The build is
--builds clean builds of the kernel's libbpf with make -j4. Each round runs
every configuration once, in a rotated order. Results go to --out:
results.csv (one row per run), summary.md (medians across rounds), and per-run
probe samples and scheduler output.

A run is retried once if the VM was paused during it (the guest wall clock
jumped ahead of CLOCK_MONOTONIC) or the scheduler exited early.

Cache protocol: before the first round one unmeasured build warms the page cache
(sources, headers, compiler binaries); every measured build then writes to a
fresh, empty OUTPUT directory, so each run is a clean build with a warm cache.
No ccache is used. System settings are recorded in system.txt.
"""

import argparse
import csv
from contextlib import ExitStack
import os
from pathlib import Path
import shutil
import signal
import statistics
import subprocess
import sys
import tempfile
import time

HERE = Path(__file__).resolve().parent
PROJECT = HERE.parent
PROBE = HERE / "latency_probe"
SCHED = PROJECT / "linux-source-7.0.0/tools/sched_ext/build/bin/scx_simple"
LIBBPF = PROJECT / "linux-source-7.0.0/tools/lib/bpf"
SCX = Path("/sys/kernel/sched_ext")
CONFIGS = ["idle", "eevdf", "scx", "static", "reserve", "borrow"]
DEFAULT_CONFIGS = ["idle", "eevdf", "static", "reserve", "borrow"]
SCHED_CONFIGS = {"scx", "reserve", "borrow"}
PAUSE_LIMIT_S = 2.0
NCPU = 4


def sched_opts(cfg, mask):
    return {"scx": [], "reserve": ["-r", mask], "borrow": ["-r", mask, "-b"]}[cfg]


def cpu_list(cpus):
    return ",".join(str(c) for c in sorted(cpus))


def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def scx_state():
    try:
        return (SCX / "state").read_text().strip()
    except FileNotFoundError:
        return "disabled"


def wait_until(check, what, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if check():
            return
        time.sleep(0.1)
    raise RuntimeError(f"timed out after {timeout} s waiting for {what}")


def cpu_times():
    """(total, idle, steal) for the whole machine, then per CPU, from /proc/stat."""
    out = {}
    for line in Path("/proc/stat").read_text().splitlines():
        name, *vals = line.split()
        if not name.startswith("cpu"):
            continue
        fields = [int(x) for x in vals]
        user, nice, system, idle, iowait, irq, softirq, steal = (fields + [0] * 8)[:8]
        out[name] = (user + nice + system + idle + iowait + irq + softirq + steal, idle + iowait, steal)
    return out


def busy_pct(a, b, name):
    total = (b[name][0] - a[name][0]) or 1
    return round(100.0 * (total - (b[name][1] - a[name][1])) / total, 1)


def in_group(group, cmd, cpus=None):
    """Command that joins @group (if any), then execs @cmd, optionally pinned."""
    if group is not None:
        cmd = ["sh", "-ec", 'echo $$ > "$1/cgroup.procs"; shift; exec "$@"', "sh", str(group), *cmd]
    if cpus:
        cmd = ["taskset", "-c", cpus, *cmd]
    return cmd


def parse_kv(line):
    return dict(f.split("=", 1) for f in line.split() if "=" in f)


def run_once(cfg, rnd, attempt, args, groups, run_dir):
    fg, build = groups
    run_dir.mkdir(parents=True, exist_ok=True)
    row = {"round": rnd, "config": cfg, "attempt": attempt, "status": "ok"}
    if scx_state() != "disabled":
        raise RuntimeError(f"sched_ext is {scx_state()} before {cfg}; expected disabled")

    with ExitStack() as stack:
        sched = None
        if cfg in SCHED_CONFIGS:
            out = stack.enter_context((run_dir / "scheduler.txt").open("w"))
            sched = subprocess.Popen([str(SCHED), "-F", str(fg), "-B", str(build),
                                      *sched_opts(cfg, args.reserve_mask)],
                                     stdout=out, stderr=subprocess.STDOUT)

            def stop_sched():
                if sched.poll() is None:
                    sched.terminate()
                    try:
                        sched.wait(timeout=30)
                    except subprocess.TimeoutExpired:
                        sched.kill()
                        sched.wait()
            stack.callback(stop_sched)
            wait_until(lambda: sched.poll() is not None or (
                scx_state() == "enabled" and (SCX / "root/ops").read_text().strip() == "build_latency"),
                "build_latency to attach", 30)
            if sched.poll() is not None:
                raise RuntimeError(f"scheduler exited with {sched.returncode}; see {run_dir}/scheduler.txt")

        probe_cpus = cpu_list(args.reserved) if cfg == "static" else None
        probe = subprocess.Popen(
            in_group(fg, [str(PROBE), "-p", str(args.period_us), "-w", str(args.work_us),
                          "-o", str(run_dir / "lateness_us.txt")], probe_cpus),
            stdout=subprocess.PIPE, text=True)

        def stop_probe():
            if probe.poll() is None:
                probe.kill()
                probe.wait()
        stack.callback(stop_probe)
        time.sleep(1)  # let the probe settle before the build starts

        t0, r0, cpu0 = time.monotonic(), time.time(), cpu_times()
        if cfg == "idle":
            time.sleep(args.idle_s)
            build_rc = 0
        else:
            work = Path(tempfile.mkdtemp(prefix=f"eval-{cfg}-"))
            stack.callback(shutil.rmtree, work, ignore_errors=True)
            script = (f'for i in $(seq {args.builds}); do mkdir -p "{work}/$i" && '
                      f'make -s -C "{LIBBPF}" -j{args.jobs} OUTPUT="{work}/$i/" >/dev/null; done')
            with (run_dir / "build.txt").open("w") as blog:
                proc = subprocess.Popen(
                    in_group(build, ["sh", "-ec", script],
                             cpu_list(set(range(NCPU)) - args.reserved) if cfg == "static" else None),
                    stdout=blog, stderr=subprocess.STDOUT, start_new_session=True)

                def stop_build():
                    # On Ctrl+C or an error, kill the whole build (make and compilers).
                    if proc.poll() is None:
                        try:
                            os.killpg(proc.pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                        proc.wait()
                stack.callback(stop_build)
                while proc.poll() is None:
                    time.sleep(0.2)
                    if sched is not None and sched.poll() is not None:
                        stop_build()
                        break
                build_rc = proc.returncode
        t1, r1, cpu1 = time.monotonic(), time.time(), cpu_times()

        sched_alive = sched is None or (sched.poll() is None and scx_state() == "enabled")
        probe.send_signal(signal.SIGTERM)
        probe_out, _ = probe.communicate(timeout=30)
        summary = parse_kv(probe_out.strip().splitlines()[-1]) if probe_out.strip() else {}

    # Scheduler stopped by the ExitStack above; it must detach.
    wait_until(lambda: scx_state() == "disabled", "sched_ext to detach", 30)

    total = (cpu1["cpu"][0] - cpu0["cpu"][0]) or 1
    row.update({
        "build_wall_s": round(t1 - t0, 2) if cfg != "idle" else "",
        "cpu_busy_pct": busy_pct(cpu0, cpu1, "cpu"),
        "cpu_busy_per_cpu": ";".join(str(busy_pct(cpu0, cpu1, f"cpu{c}")) for c in range(NCPU)),
        "steal_pct": round(100.0 * (cpu1["cpu"][2] - cpu0["cpu"][2]) / total, 2),
        "wall_minus_mono_s": round((r1 - r0) - (t1 - t0), 2),
    })
    for key in ("samples", "mean_us", "p50_us", "p95_us", "p99_us", "p999_us", "max_us",
                "misses", "miss_pct", "periods"):
        row[key] = summary.get(key, "")
    if sched is not None:
        rows = [l for l in (run_dir / "scheduler.txt").read_text().splitlines() if l.startswith("local=")]
        if rows:
            kv = parse_kv(rows[-1])
            for key in ("borrow_runs", "reclaim", "reclaim_self", "pinned_preempt", "guard_fire"):
                if key in kv:
                    row[key] = kv[key]

    if build_rc != 0:
        row["status"] = f"build_failed_rc{build_rc}"
    elif not sched_alive:
        row["status"] = "scheduler_exited"
    elif not summary:
        row["status"] = "probe_no_output"
    elif abs(row["wall_minus_mono_s"]) > PAUSE_LIMIT_S:
        row["status"] = "vm_paused"
    return row


def write_summary(rows, path, args):
    ok = [r for r in rows if r["status"] == "ok"]
    med = lambda vals: statistics.median(vals) if vals else float("nan")
    lines = [
        f"# Evaluation summary ({time.strftime('%Y-%m-%d %H:%M')})", "",
        f"Probe: period {args.period_us} us, work {args.work_us} us. "
        f"Build: {args.builds} clean libbpf builds, make -j{args.jobs}, warm page cache. "
        f"Reserved CPUs: {cpu_list(args.reserved)} (-r {args.reserve_mask}). "
        f"Rounds: {args.rounds}. Values are medians across valid rounds.", "",
        "| config | runs | build wall s | vs eevdf | CPU busy % | p50 us | p95 us | p99 us | p99.9 us | max us | miss % |",
        "|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    base = med([float(r["build_wall_s"]) for r in ok if r["config"] == "eevdf"])
    for cfg in CONFIGS:
        rs = [r for r in ok if r["config"] == cfg]
        if not rs:
            continue
        g = lambda k: med([float(r[k]) for r in rs if r[k] != ""])
        wall = g("build_wall_s") if cfg != "idle" else float("nan")
        rel = f"{wall / base:.2f}x" if cfg != "idle" and base == base and base else "-"
        lines.append(f"| {cfg} | {len(rs)} | {'-' if cfg == 'idle' else f'{wall:.1f}'} | {rel} | "
                     f"{g('cpu_busy_pct'):.1f} | {g('p50_us'):.0f} | {g('p95_us'):.0f} | "
                     f"{g('p99_us'):.0f} | {g('p999_us'):.0f} | {g('max_us'):.0f} | {g('miss_pct'):.2f} |")
    bad = [r for r in rows if r["status"] != "ok"]
    if bad:
        lines += ["", "Runs excluded: " + ", ".join(
            f"round {r['round']} {r['config']} attempt {r['attempt']}: {r['status']}" for r in bad)]
    path.write_text("\n".join(lines) + "\n")
    return "\n".join(lines)


def write_system_info(args, configs):
    """Record the settings the results depend on (proposal: report system settings)."""
    def sh(cmd):
        try:
            return subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=20).stdout.strip()
        except Exception as error:
            return f"<{error}>"
    lines = [
        f"date: {time.strftime('%Y-%m-%d %H:%M:%S %Z')}",
        f"command: {' '.join(sys.argv)}",
        f"configs: {','.join(configs)} rounds={args.rounds} builds={args.builds} jobs={args.jobs} "
        f"period_us={args.period_us} work_us={args.work_us} idle_s={args.idle_s} "
        f"reserve_mask={args.reserve_mask} warmup={not args.no_warmup}",
        f"uname: {sh('uname -a')}",
        f"cmdline: {sh('cat /proc/cmdline')}",
        f"clocksource: {sh('cat /sys/devices/system/clocksource/clocksource0/current_clocksource')}",
        f"config_hz: {sh('grep -E "^CONFIG_HZ=|^CONFIG_NO_HZ_FULL=|^CONFIG_PREEMPT" /boot/config-$(uname -r) | tr "\n" " "')}",
        "cpu: " + "; ".join(" ".join(l.split()) for l in sh("lscpu").splitlines()
                            if l.split(":")[0].strip() in ("Model name", "CPU(s)", "Hypervisor vendor",
                                                            "Thread(s) per core", "NUMA node(s)")),
        f"memory: {sh('free -m | sed -n 2p')}",
        f"compiler: {sh('gcc --version | head -1')}",
        f"ccache_in_path: {bool(shutil.which('ccache'))}",
        f"sha256 scheduler: {sh(f'sha256sum {SCHED}')}",
        f"sha256 probe: {sh(f'sha256sum {PROBE}')}",
        f"sha256 eval script: {sh(f'sha256sum {Path(__file__).resolve()}')}",
    ]
    (args.out / "system.txt").write_text("\n".join(lines) + "\n")


def main():
    # SIGTERM (e.g. from timeout or kill) unwinds like Ctrl+C, so the cleanup
    # callbacks stop the build, the probe and the scheduler.
    signal.signal(signal.SIGTERM, lambda signum, frame: sys.exit(128 + signum))
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--rounds", type=int, default=3)
    ap.add_argument("--builds", type=int, default=10, help="clean libbpf builds per run")
    ap.add_argument("--jobs", type=int, default=4, help="make -j value")
    ap.add_argument("--period-us", type=int, default=10000)
    ap.add_argument("--work-us", type=int, default=1000)
    ap.add_argument("--idle-s", type=int, default=15, help="length of the probe-only run")
    ap.add_argument("--configs", default=",".join(DEFAULT_CONFIGS))
    ap.add_argument("--reserve-mask", default="0x3",
                    help="CPU mask for -r and for the static split (default 0x3: CPUs 0-1)")
    ap.add_argument("--no-warmup", action="store_true", help="skip the cache warm-up build")
    ap.add_argument("--out", type=Path,
                    default=PROJECT / "Logs" / f"eval-{time.strftime('%Y%m%d-%H%M%S')}")
    ap.add_argument("--no-cgroups", action="store_true",
                    help="testing only: skip cgroups (no root needed; scheduler configs not allowed)")
    args = ap.parse_args()
    configs = [c for c in args.configs.split(",") if c]
    if unknown := set(configs) - set(CONFIGS):
        ap.error(f"unknown configs {sorted(unknown)}")
    if args.no_cgroups and set(configs) & SCHED_CONFIGS:
        ap.error("--no-cgroups cannot run scheduler configs")
    try:
        mask = int(args.reserve_mask, 16)
    except ValueError:
        ap.error("--reserve-mask must be hexadecimal")
    args.reserved = {c for c in range(NCPU) if mask >> c & 1}
    if not args.reserved or mask >> NCPU or len(args.reserved) == NCPU:
        ap.error(f"--reserve-mask must name some but not all of CPUs 0-{NCPU - 1}")
    if not args.no_cgroups and os.geteuid() != 0:
        sys.exit("Run with sudo (cgroups and sched_ext need root)")
    for path in (PROBE, LIBBPF / "Makefile") + ((SCHED,) if set(configs) & SCHED_CONFIGS else ()):
        if not path.exists():
            sys.exit(f"Missing {path}")
    if not {0, 1, 2, 3} <= os.sched_getaffinity(0):
        sys.exit("Needs CPUs 0-3")
    if scx_state() != "disabled":
        sys.exit(f"sched_ext is {scx_state()}; it must start disabled")

    args.out.mkdir(parents=True, exist_ok=True)
    rows = []
    csv_path = args.out / "results.csv"
    fields = ["round", "config", "attempt", "status", "build_wall_s", "cpu_busy_pct",
              "cpu_busy_per_cpu", "steal_pct",
              "wall_minus_mono_s", "samples", "periods", "mean_us", "p50_us", "p95_us", "p99_us",
              "p999_us", "max_us", "misses", "miss_pct", "borrow_runs", "reclaim", "reclaim_self",
              "pinned_preempt", "guard_fire"]
    write_system_info(args, configs)
    started = time.monotonic()
    log(f"output in {args.out}; {args.rounds} rounds x {len(configs)} configs")
    with ExitStack() as cleanup:
        # Results written as root under sudo: hand them back to the user.
        if os.environ.get("SUDO_UID"):
            cleanup.callback(subprocess.run, ["chown", "-R",
                             f"{os.environ['SUDO_UID']}:{os.environ.get('SUDO_GID', os.environ['SUDO_UID'])}",
                             str(args.out)], check=False)
        groups = (None, None)
        if not args.no_cgroups:
            root = Path(tempfile.mkdtemp(prefix="eval-", dir="/sys/fs/cgroup"))
            cleanup.callback(root.rmdir)
            groups = (root / "foreground", root / "build")
            for g in groups:
                g.mkdir()
                cleanup.callback(g.rmdir)
        if not args.no_warmup and set(configs) - {"idle"}:
            log("cache warm-up build (not measured) ...")
            work = Path(tempfile.mkdtemp(prefix="eval-warmup-"))
            cleanup.callback(shutil.rmtree, work, ignore_errors=True)
            subprocess.run(["make", "-s", "-C", str(LIBBPF), f"-j{args.jobs}", f"OUTPUT={work}/"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
        with csv_path.open("w", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
            writer.writeheader()
            for rnd in range(1, args.rounds + 1):
                k = (rnd - 1) % len(configs)
                for cfg in configs[k:] + configs[:k]:
                    for attempt in (1, 2):
                        log(f"round {rnd}/{args.rounds} {cfg} attempt {attempt} ...")
                        row = run_once(cfg, rnd, attempt, args, groups,
                                       args.out / f"r{rnd}-{cfg}-a{attempt}")
                        rows.append(row)
                        writer.writerow(row)
                        f.flush()
                        log(f"  {row['status']} build={row['build_wall_s'] or '-'}s "
                            f"p99={row['p99_us']}us miss={row['miss_pct']}% "
                            f"busy={row['cpu_busy_pct']}% wall-mono={row['wall_minus_mono_s']}s")
                        if row["status"] == "ok":
                            break
                        if row["status"].startswith("build_failed"):
                            sys.exit(f"build failed; see {args.out}/r{rnd}-{cfg}-a{attempt}/build.txt")
                if rnd < args.rounds:
                    per_round = (time.monotonic() - started) / rnd
                    eta = time.time() + per_round * (args.rounds - rnd)
                    log(f"round {rnd} done; estimated finish {time.strftime('%H:%M', time.localtime(eta))}")
    print(write_summary(rows, args.out / "summary.md", args))
    log(f"done in {(time.monotonic() - started) / 60:.1f} min (guest time); results in {args.out}")


if __name__ == "__main__":
    main()
