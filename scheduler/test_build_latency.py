#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0
"""Verify classification, fixed CPU reservation and bounded borrowing with GCC children."""

import argparse
from contextlib import ExitStack
import os
from pathlib import Path
import signal
import subprocess
import tempfile
import time


def wait_for(check, description, timeout=10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = check()
        if result:
            return result
        time.sleep(0.05)
    raise RuntimeError(f"Timed out waiting for {description}")


SCX = Path("/sys/kernel/sched_ext")


def start_worker(cleanup, group, cpu, stderr=None):
    worker = subprocess.Popen(
        ["taskset", "-c", cpu, "sh", "-ec",
         'echo $$ > "$1/cgroup.procs"; exec yes', "sh", str(group)],
        stdout=subprocess.DEVNULL, stderr=stderr)

    def stop():
        worker.terminate()
        code = worker.wait()
        if stderr is not None:
            print(f"cleanup cpu={cpu} pid={worker.pid} returncode={code}", flush=True)

    cleanup.callback(stop)
    return worker


def wait_for_enrollment(worker, group, cpu):
    def enrolled():
        if worker.poll() is not None:
            raise RuntimeError(f"CPU {cpu} worker {worker.pid} exited with {worker.returncode}")
        return str(worker.pid) in (group / "cgroup.procs").read_text().split()

    wait_for(enrolled, f"load worker on CPU {cpu} to join {group.name}")


def check_workers(cleanup, unrelated, attached, reservation=False, ops="build_latency"):
    generation = (SCX / "enable_seq").read_text()

    def check_state():
        state = (SCX / "state").read_text().strip()
        if (SCX / "enable_seq").read_text() != generation:
            raise RuntimeError("Scheduler attachment changed during the worker check")
        if attached is None:
            if state != "disabled":
                raise RuntimeError(f"Expected disabled sched_ext, found {state}")
        elif (attached.poll() is not None or state != "enabled" or
              (SCX / "root/ops").read_text().strip() != ops):
            raise RuntimeError(f"{ops} exited or detached during the worker check")

    def runtime(proc):
        try:
            return int((proc / "schedstat").read_text().split()[0])
        except (FileNotFoundError, ProcessLookupError):
            return None

    check_state()
    mode = "sched_ext disabled"
    if attached is not None:
        mode = f"{ops} attached, " + ("CPUs 0-1 reserved" if reservation else "reservation off")
    print(f"Worker check with {mode}", flush=True)
    workers = []
    failed = False
    for cpu in ("2", "3"):
        errors = cleanup.enter_context(tempfile.TemporaryFile())
        worker = start_worker(cleanup, unrelated, cpu, stderr=errors)
        print(f"launch cpu={cpu} pid={worker.pid} target={unrelated}", flush=True)
        proc = Path("/proc") / str(worker.pid)
        workers.append((cpu, worker, proc, errors))
        try:
            wait_for_enrollment(worker, unrelated, cpu)
        except RuntimeError as error:
            print(error, flush=True)
            failed = True

    # Sample after enrollment so CPU time used by taskset itself cannot pass the check.
    check_state()
    starts = [runtime(proc) for _, _, proc, _ in workers]
    time.sleep(1)
    for (cpu, worker, proc, errors), start in zip(workers, starts):
        end = runtime(proc)
        delta = end - start if end is not None and start is not None else None
        members = (unrelated / "cgroup.procs").read_text().split()
        member = str(worker.pid) in members
        try:
            name = (proc / "comm").read_text().strip()
            affinity = sorted(os.sched_getaffinity(worker.pid))
            cgroup = (proc / "cgroup").read_text().strip()
        except (FileNotFoundError, ProcessLookupError):
            name, affinity, cgroup = None, [], None
        code = worker.poll()
        errors.seek(0)
        stderr = errors.read().decode(errors="replace")
        check_state()
        print(f"cpu={cpu} pid={worker.pid} comm={name} returncode={code} "
              f"affinity={affinity} in_cgroup.procs={member} members={members} cgroup={cgroup!r} "
              f"runtime_ns={end} delta_ns={delta} stderr={stderr!r}", flush=True)
        if (code is not None or not member or name != "yes" or
                affinity != [int(cpu)] or delta is None or delta <= 0):
            failed = True

    check_state()
    if failed:
        raise SystemExit("FAIL worker check")
    print("PASS both enrolled workers accumulated CPU time", flush=True)


def proc_tree(pid):
    """Return pid and all its descendants, parents first."""
    pids, todo = [], [str(pid)]
    while todo:
        cur = todo.pop(0)
        pids.append(cur)
        for task in Path(f"/proc/{cur}/task").glob("*"):
            try:
                todo += (task / "children").read_text().split()
            except (FileNotFoundError, ProcessLookupError):
                pass
    return pids


def task_snapshot(pid):
    proc = Path("/proc") / str(pid)
    try:
        status = dict(line.split(":\t", 1) for line in (proc / "status").read_text().splitlines()
                      if ":\t" in line)
        stat = (proc / "stat").read_text().rsplit(")", 1)[1].split()
        run_ns, wait_ns, slices = (proc / "schedstat").read_text().split()
        wchan = (proc / "wchan").read_text().strip() or "-"
        cgroup = (proc / "cgroup").read_text().strip()
    except (FileNotFoundError, ProcessLookupError, ValueError):
        return f"pid={pid} gone"
    return (f"pid={pid} comm={status.get('Name', '?').strip()} state={status.get('State', '?').strip()!r} "
            f"cpus={status.get('Cpus_allowed_list', '?').strip()} last_cpu={stat[36]} "
            f"run_ns={run_ns} wait_ns={wait_ns} timeslices={slices} "
            f"vol_ctxt={status.get('voluntary_ctxt_switches', '?').strip()} "
            f"nonvol_ctxt={status.get('nonvoluntary_ctxt_switches', '?').strip()} "
            f"wchan={wchan} cgroup={cgroup!r}")


def scx_snapshot():
    lines = [f"sched_ext state={(SCX / 'state').read_text().strip()}"]
    root = SCX / "root"
    if root.is_dir():
        for f in sorted(root.iterdir()):
            try:
                text = f.read_text().strip()
            except OSError as error:
                text = f"<{error}>"
            lines.append(f"root/{f.name}: " + text.replace("\n", " | "))
    return lines


def compile_in(group, affinity, on_timeout=None):
    # Only the driver joins explicitly. cc1 inherits its membership on fork.
    command = ['sh', '-ec', 'echo $$ > "$1/cgroup.procs"; exec gcc -S -x c - -o /dev/null',
               'sh', str(group)]
    if affinity:
        command = ["taskset", "-c", affinity, *command]
    with subprocess.Popen(command, stdin=subprocess.PIPE, start_new_session=True) as gcc:
        def sleeping_cc1():
            if gcc.poll() is not None:
                raise RuntimeError(f"gcc exited early with status {gcc.returncode}")
            children = Path(f"/proc/{gcc.pid}/task/{gcc.pid}/children")
            for pid in children.read_text().split():
                proc = Path("/proc") / pid
                if ((proc / "comm").read_text().strip() == "cc1" and
                        "State:\tS" in (proc / "status").read_text()):
                    return proc

        def diagnose(reason):
            # Capture state while the scheduler is still attached and before
            # the compiler tree is killed in the finally block below.
            if on_timeout is not None:
                try:
                    on_timeout(gcc.pid, reason)
                except Exception as error:
                    print(f"DIAG failed: {error!r}", flush=True)

        try:
            try:
                child = wait_for(sleeping_cc1, "cc1 to block on compiler input")
            except RuntimeError as error:
                diagnose(f"before stdin: {error}")
                raise
            membership = (child / "cgroup").read_text().splitlines()
            if f"0::/{group.relative_to('/sys/fs/cgroup')}" not in membership:
                raise RuntimeError(f"{child} has unexpected membership {membership}")
            # Field 39 of /proc/PID/stat is the last CPU on which the task ran.
            last_cpu = int((child / "stat").read_text().rsplit(")", 1)[1].split()[36])
            # Supplying stdin wakes cc1 after exec, even for this tiny compile.
            try:
                gcc.communicate(b"int answer(void) { return 42; }\n", timeout=10)
            except subprocess.TimeoutExpired:
                diagnose("after stdin: compile did not finish within 10 s")
                raise
        finally:
            # A stalled compiler must not hold up scheduler detachment on timeout.
            if gcc.poll() is None:
                try:
                    os.killpg(gcc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
        if gcc.returncode:
            raise RuntimeError(f"gcc exited with status {gcc.returncode}")
        return gcc.pid, child.name, last_cpu


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--attach", action="store_true",
                      help="attach build_latency with reservation off for --workers-only")
    mode.add_argument("--reservation", action="store_true",
                        help="reserve CPUs 0-1 and check placement on the four-vCPU VM")
    mode.add_argument("--borrow", action="store_true",
                      help="reserve CPUs 0-1 with borrowing (-b); check borrowing and foreground reclaim")
    parser.add_argument("--workers-only", action="store_true",
                        help="check CPU 2 and 3 workers only (attach with --attach or --reservation)")
    parser.add_argument("--scheduler", type=Path,
                        help="with --workers-only --attach, run this other scx binary (no build_latency options)")
    parser.add_argument("--ops", default="simple",
                        help="sched_ext ops name expected from --scheduler (default: simple)")
    args = parser.parse_args()
    if args.scheduler and not (args.workers_only and args.attach):
        parser.error("--scheduler requires --workers-only --attach")
    if args.attach and not args.workers_only:
        parser.error("--attach requires --workers-only")
    if args.borrow and args.workers_only:
        parser.error("--borrow cannot be combined with --workers-only")
    if args.workers_only and (SCX / "state").read_text().strip() != "disabled":
        raise SystemExit("Worker check must start with sched_ext disabled")
    if os.geteuid() != 0:
        raise SystemExit("Run this test with sudo to create cgroups and attach sched_ext")
    if (args.reservation or args.borrow) and not {0, 1, 2, 3} <= os.sched_getaffinity(0):
        raise SystemExit("Reservation test requires access to CPUs 0-3")
    sched = args.scheduler.resolve() if args.scheduler else Path(__file__).resolve().parent / "build/bin/scx_simple"
    with ExitStack() as cleanup:
        root = Path(tempfile.mkdtemp(prefix="build-latency-", dir="/sys/fs/cgroup"))
        cleanup.callback(root.rmdir)
        groups = [root / name for name in ("foreground", "build", "unrelated")]
        for group in groups:
            group.mkdir()
            cleanup.callback(group.rmdir)
        if args.workers_only and not (args.attach or args.reservation):
            check_workers(cleanup, groups[2], None)
            return
        tmp = Path(cleanup.enter_context(tempfile.TemporaryDirectory()))
        log = tmp / "stats"
        output = cleanup.enter_context(log.open("w"))
        options = [sched, "-F", groups[0], "-B", groups[1], "-w", "cc1"]
        if args.scheduler:
            options = [sched]
        if args.reservation or args.borrow:
            options += ["-r", "0x3"]
        if args.borrow:
            options += ["-b"]
        proc = cleanup.enter_context(subprocess.Popen(options, stdout=output))
        cleanup.callback(proc.terminate)

        def reports():
            if proc.poll() is not None:
                raise RuntimeError(f"Scheduler exited early with status {proc.returncode}")
            # Ignore an in-progress output line.
            return [dict(field.split("=", 1) for field in line.split())
                    for line in log.read_text().split("\n")[:-1]]

        def later_reports(count):
            rows = reports()
            if len(rows) >= count:
                return rows

        def percpu(row, name):
            return [int(n) for n in row[name].split(",")]

        def build_counts(row):
            return percpu(row, "build_cpu_runs")

        def fresh_row(description):
            # Wait for two new reports so the last one was sampled afterwards.
            n = len(reports())
            started = time.monotonic()
            rows = wait_for(lambda: later_reports(n + 2), description, timeout=30)
            waited = time.monotonic() - started
            if waited > 10:
                print(f"NOTE {description} took {waited:.1f} s", flush=True)
            return rows[-1]

        wait_for(reports, "scheduler attachment")

        def final_stats():
            # Runs before the scheduler is terminated (ExitStack is LIFO).
            rows = log.read_text().split("\n")[:-1]
            print(f"FINAL scheduler_stats {rows[-1] if rows else '<none>'}", flush=True)
        if not args.scheduler:
            cleanup.callback(final_stats)
        if args.workers_only:
            try:
                check_workers(cleanup, groups[2], proc, args.reservation,
                              args.ops if args.scheduler else "build_latency")
            finally:
                # Detach before waiting for workers that may have been starved.
                proc.terminate()
                proc.wait()
            return

        load_pids = []

        def diagnose(gcc_pid, reason):
            print(f"DIAG compile failed {reason}: gcc pid={gcc_pid} (scheduler still attached)", flush=True)
            for sample in (1, 2):
                print(f"DIAG sample {sample} monotonic={time.monotonic():.3f}", flush=True)
                for pid in proc_tree(gcc_pid):
                    print(f"DIAG compile {task_snapshot(pid)}", flush=True)
                for pid in load_pids:
                    print(f"DIAG load {task_snapshot(pid)}", flush=True)
                for line in scx_snapshot():
                    print(f"DIAG {line}", flush=True)
                rows = log.read_text().split("\n")[:-1]
                print(f"DIAG scheduler_stats {rows[-1] if rows else '<none>'}", flush=True)
                if sample == 1:
                    time.sleep(1)
            for pid in proc_tree(gcc_pid):
                try:
                    sched = (Path("/proc") / pid / "sched").read_text().rstrip()
                except (FileNotFoundError, ProcessLookupError):
                    continue
                print(f"DIAG /proc/{pid}/sched:", flush=True)
                for line in sched.splitlines():
                    print(f"DIAG   {line}", flush=True)

        def check_case(group, affinity=None, allowed=None, must_run_on=None):
            start_row = reports()[-1]
            before = build_counts(start_row)
            driver, child, last_cpu = compile_in(group, affinity, on_timeout=diagnose)
            # After exit, wait for two fresh reports so the final counters and
            # PID both come from a sample taken after the last cc1 switch-in.
            # The loader prints once per sleep(1); on the test VM sleep(1) often
            # takes about 4 s, so allow 30 s and report slow waits.
            row = fresh_row("final scheduler counters")
            if row[f"{group.name}_pid"] != child:
                raise RuntimeError(f"Missing cc1 PID {child} in {group.name}: {row}")
            result = f"gcc pid={driver} -> cc1 pid={child} class={group.name}"
            if allowed:
                if last_cpu not in allowed:
                    raise RuntimeError(f"{result} sampled CPU {last_cpu}, expected {allowed}")
                result += f" affinity={affinity} last_cpu={last_cpu}"
                if group.name == "build":
                    observed = {cpu: count - before[cpu]
                                for cpu, count in enumerate(build_counts(row))
                                if count != before[cpu]}
                    if not observed or not observed.keys() <= allowed:
                        raise RuntimeError(f"{result} run counts {observed}, expected {allowed}")
                    if must_run_on and not observed.keys() & must_run_on:
                        raise RuntimeError(f"{result} run counts {observed}, "
                                           f"expected at least one run on {must_run_on}")
                    result += f" observed_runs_by_cpu={observed}"
            print(f"PASS {result}", flush=True)
            return start_row, row

        if not (args.reservation or args.borrow):
            for group in groups:
                check_case(group)
            return

        foreground, build, unrelated = groups

        def start_loads(specs):
            loads = []
            for group, cpu in specs:
                load = start_worker(cleanup, group, cpu)
                loads.append(load)
                load_pids.append(load.pid)
                wait_for_enrollment(load, group, cpu)
            return loads

        def delta(before_row, after_row, name):
            return [b - a for a, b in zip(percpu(before_row, name), percpu(after_row, name))]

        if args.borrow:
            # Phase 1, borrowing: unrelated loads keep build CPUs 2-3 busy while
            # reserved CPUs 0-1 are idle and no foreground work exists. A build
            # compile must then run on a reserved CPU it is allowed to use.
            loads = start_loads([(unrelated, "2"), (unrelated, "3")])
            for affinity, allowed, must in [("0-3", {0, 1, 2, 3}, {0, 1}),
                                            ("0,2", {0, 2}, {0})]:
                check_case(build, affinity, allowed, must_run_on=must)

            # Phase 2, reclaim: four CPU-bound builds keep both reserved CPUs
            # borrowed. A foreground compile must preempt a borrowed CPU at
            # wakeup and run on the reserved CPUs.
            loads += start_loads([(build, "0-3")] * 4)
            start_row = reports()[-1]
            row = fresh_row("borrowing counters")
            runs = delta(start_row, row, "borrow_runs")
            if runs[0] <= 0 or runs[1] <= 0:
                raise RuntimeError(f"Build loads did not borrow CPUs 0 and 1: borrow_runs delta={runs}")
            print(f"PASS four build loads borrow both reserved CPUs: borrow_runs delta={runs}", flush=True)
            start_row, row = check_case(foreground, "0-3", {0, 1})
            reclaim = delta(start_row, row, "reclaim")
            if reclaim[0] + reclaim[1] <= 0:
                raise RuntimeError(f"Foreground compile ran without reclaiming a borrowed CPU: "
                                   f"reclaim delta={reclaim}")
            print(f"PASS foreground wakeups reclaimed borrowed CPUs: reclaim delta={reclaim} "
                  f"reclaim_self delta={delta(start_row, row, 'reclaim_self')}", flush=True)
            if any(load.poll() is not None for load in loads):
                raise RuntimeError("A CPU load worker exited during the borrowing test")
            return
        # Exercise ordinary and single-CPU wakeups before introducing load.
        check_case(unrelated, "0-3", {0, 1, 2, 3})
        check_case(unrelated, "0", {0})

        # Two foreground workers keep CPU 1 contended. Shared tasks pinned
        # there must still run. Keep CPUs 2-3 busy for the no-borrowing cases.
        loads = []
        for group, cpu in [(foreground, "1"), (foreground, "1"),
                           (unrelated, "2"), (unrelated, "3")]:
            load = start_worker(cleanup, group, cpu)
            loads.append(load)
            load_pids.append(load.pid)
            wait_for_enrollment(load, group, cpu)

        for group, affinity, allowed in [(foreground, "0", {0}), (unrelated, "1", {1}),
                                         (unrelated, "3", {3}), (build, "0-3", {2, 3}),
                                         (build, "0,2", {2}), (build, "1", {1}),
                                         (build, "0-1", {0, 1})]:
            check_case(group, affinity, allowed)
        if any(load.poll() is not None for load in loads):
            raise RuntimeError("A CPU load worker exited during the reservation test")


if __name__ == "__main__":
    main()
