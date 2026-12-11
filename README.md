# build_latency: protecting interactive latency during parallel builds with sched_ext

CSE 506 (Operating Systems), Stony Brook University, Fall 2026. Aaryaman Jhatakia.

`build_latency` is a [sched_ext](https://docs.kernel.org/scheduler/sched-ext.html) scheduler written in eBPF, named for the problem it targets: interactive latency during builds.
Its reserved CPUs act like an express lane for interactive work. Builds may use the lane while it is empty, and must leave the moment an interactive task arrives.
- **Classification:** tasks are classified by cgroup v2 membership.
- **Reservation:** the reserved CPUs prefer foreground (interactive) work.
- **Borrowing:** build tasks may borrow idle reserved CPUs in 5 ms slices.
- **Reclaim:** a waking foreground task takes a borrowed CPU back at once with an inter-processor kick (`SCX_KICK_PREEMPT`).

**File names.** The source files keep the names of the upstream example they were derived from (`scx_simple.bpf.c`, `scx_simple.c`, `scx_simple.h`), so the kernel's build system and the diff against upstream stay simple.
- These three files *are* `build_latency`: `scx_simple.bpf.c` holds the scheduling policy, which runs in the kernel, and `scx_simple.c` is the user-space loader.
- While the scheduler is attached, `cat /sys/kernel/sched_ext/root/ops` prints `build_latency`.

- **Report:** [`report/report.pdf`](report/report.pdf)
- **Demo video (Zoom):** https://stonybrook.zoom.us/rec/share/D13aOxTZXybcdXZWgFlfl2nOjCI8MdJFu8T-nYrvHn8JeU7HHU94bS08n37BVIFw.WV4g-OVEZSHDdWsr

## Key result

The foreground probe wakes every 10 ms and does 1 ms of work. The build is 10 clean `libbpf` builds with `make -j4`. The VM has 4 vCPUs. The table shows means over 10 interleaved rounds.

| Configuration | Probe p99 lateness | Deadline misses | Build time |
|---|---|---|---|
| Linux default (EEVDF) | 4.77 ms | 0.37% | 23.6 s |
| sched_ext policy, no reservation | 11.18 ms | 4.37% | 18.6 s |
| EEVDF + static cpuset (probe on CPUs 0–1, build on 2–3) | 1.72 ms | 0 | 29.3 s |
| `build_latency -r 0x3` (fixed reservation) | 1.63 ms | 0 | 29.4 s |
| **`build_latency -r 0x3 -b` (reservation + borrowing)** | **2.65 ms** | **0** | **17.0 s** |

The paired tests are pre-registered, n = 10, with Holm correction:
- **Borrowing vs. EEVDF:** p99 is 0.55× (95% CI 0.51–0.60, p = 8e-8).
- **Borrowing vs. the static split:** the build takes 0.58× as long (95% CI 0.56–0.60, p = 6e-11).

The full analysis is in [`results/final-20261210-175044/analysis.md`](results/final-20261210-175044/analysis.md).

## Repository layout

| Path | Contents |
|---|---|
| `scheduler/scx_simple.bpf.c` | The BPF scheduler (ops name `build_latency`) |
| `scheduler/scx_simple.c` | The user-space loader: options, cgroup lookup, per-second statistics |
| `scheduler/scx_simple.h` | Statistics indices shared by the two |
| `scheduler/test_build_latency.py` | Functional test harness: classification, 9 placement cases, 5 borrowing cases |
| `upstream/` | Unmodified upstream `scx_simple.bpf.c` / `scx_simple.c` from Ubuntu's `linux-source-7.0.0`, and `build_latency.patch`, the full diff from upstream |
| `eval/latency_probe.c` | Periodic foreground probe that records wake-up lateness and deadline misses |
| `eval/eval_build_latency.py` | Runs one evaluation (configurations × rounds, interleaved) |
| `eval/run_final_eval.sh` | The exact final evaluation: main experiment plus three sensitivity sweeps |
| `eval/analyze_final.py` | Pre-registered statistics: paired log ratios, t and Wilcoxon tests, Holm correction |
| `eval/make_figures.py` | The report's figures |
| `results/final-20261210-175044/` | Raw data for the report: `results.csv`, `summary.md`, `system.txt` (machine settings and SHA-256 hashes), per-run probe samples and scheduler output |
| `report/` | LaTeX source (USENIX template), figures, and the compiled PDF |
| `scripts/setup.sh` | Builds everything from a clean kernel source tree |
| `scripts/demo.sh` | The live demo from the video: loads the scheduler, runs the workload with live counters, unloads it |

## Requirements

Tested on Ubuntu with kernel `7.0.0-43-generic` in a 4-vCPU VirtualBox VM.
- **Kernel:** sched_ext must be enabled in the running kernel (`CONFIG_SCHED_CLASS_EXT=y`, Linux 6.12 or later). Check with `ls /sys/kernel/sched_ext`.
- **Packages:**

```bash
sudo apt install linux-source-7.0.0 clang llvm gcc make libelf-dev zlib1g-dev python3
# for the analysis and figures:
sudo apt install python3-scipy python3-matplotlib
# for the report:
sudo apt install texlive-latex-extra texlive-fonts-recommended texlive-latex-recommended latexmk
```

## Build

The build needs no root and takes about a minute:

```bash
scripts/setup.sh
```

The script:
1. Extracts the needed parts of `/usr/src/linux-source-7.0.0.tar.bz2` into `./linux-source-7.0.0/` (ignored by git).
2. Copies the files from `scheduler/` into its `tools/sched_ext/` directory.
3. Builds the scheduler, at `linux-source-7.0.0/tools/sched_ext/build/bin/scx_simple`.
4. Builds the probe, at `eval/latency_probe`.

The evaluation scripts expect this layout.

## Run the scheduler

```bash
# 1. Two cgroups: one for interactive work, one for the build
sudo mkdir -p /sys/fs/cgroup/fg /sys/fs/cgroup/build

# 2. Attach: reserve CPUs 0-1 for foreground work, and let builds borrow them
sudo linux-source-7.0.0/tools/sched_ext/build/bin/scx_simple \
    -F /sys/fs/cgroup/fg -B /sys/fs/cgroup/build -r 0x3 -b

# 3. In another terminal: it is attached
cat /sys/kernel/sched_ext/state /sys/kernel/sched_ext/root/ops   # enabled / build_latency

# 4. Put a shell into each cgroup and start work
echo $$ | sudo tee /sys/fs/cgroup/build/cgroup.procs; make -j4 ...   # build terminal
echo $$ | sudo tee /sys/fs/cgroup/fg/cgroup.procs; eval/latency_probe -d 10   # foreground terminal

# 5. Ctrl+C in the scheduler terminal detaches it, and Linux falls back to EEVDF
```

The loader prints per-CPU counters every second, including how often build tasks borrowed reserved CPUs (`borrow_runs`) and how often foreground tasks reclaimed them (`reclaim`).

**Loader options:**

| Option | Meaning |
|---|---|
| `-F DIR` | Foreground cgroup v2 directory (exact membership) |
| `-B DIR` | Build cgroup v2 directory (exact membership) |
| `-r HEXMASK` | Reserve CPUs for foreground work (`0x3` = CPUs 0–1). Without it, the policy is essentially upstream `scx_simple` |
| `-b` | Bounded borrowing with reclaim on wake-up (requires `-r`) |
| `-w COMM` | Report PIDs with this task name by class and their run counts by CPU (used by the tests) |
| `-f` | FIFO instead of weighted virtual time within each queue |
| `-v` | libbpf debug output |

## Live demo

This is the script shown in the demo video. It needs root and takes about two minutes:

```bash
sudo bash scripts/demo.sh
```

It waits for Enter between steps:
1. **Setup:** prints the system details and creates two cgroups, `/sys/fs/cgroup/demo-foreground` and `/sys/fs/cgroup/demo-build`.
2. **Load:** loads `build_latency` with `-r 0x3 -b`; `/sys/kernel/sched_ext/state` changes to `enabled` and `root/ops` reads `build_latency`.
3. **Run:** starts the latency probe and repeated `libbpf` builds with `make -j4`. A live line shows how many times foreground and build tasks ran, plus borrows and reclaims on CPUs 0-1. Press Enter to stop (it stops by itself after 60 s). It then prints borrows and reclaims per CPU, which only ever happen on the reserved CPUs.
4. **Unload:** the state changes back to `disabled`.

The script removes its cgroups and unloads the scheduler on exit, including on Ctrl+C.

## Functional tests

These run real `gcc` compiles in the foreground, build and unrelated cgroups, with CPU-hogging load and various CPU affinities. Each run needs root:

```bash
cd linux-source-7.0.0/tools/sched_ext
sudo python3 test_build_latency.py                 # classification
sudo python3 test_build_latency.py --reservation   # 9 placement cases
sudo python3 test_build_latency.py --borrow        # 5 borrowing / reclaim cases
cat /sys/kernel/sched_ext/state                    # must be "disabled" afterwards
```

## Reproduce the evaluation

```bash
sudo bash eval/run_final_eval.sh 2>&1 | tee eval-console.txt     # about 50 minutes
python3 eval/analyze_final.py Logs/final-<timestamp>              # statistics (Markdown)
python3 eval/make_figures.py  Logs/final-<timestamp> figs/        # figures
```

`run_final_eval.sh` runs these experiments:
- **Main experiment:** 10 rounds of 6 configurations (`idle`, `eevdf`, `scx`, `static`, `reserve`, `borrow`) in rotated order.
- **Sensitivity sweeps,** 3 rounds each: `make -j8`, a 30% foreground duty cycle, and a single reserved CPU.

How each run is controlled:
- **Cache protocol:** one unmeasured build warms the page cache before the first round, and every measured build writes to a fresh, empty output directory.
- **Discarded runs:** a run is thrown away and repeated if the host paused the VM (the guest wall clock jumped ahead of `CLOCK_MONOTONIC` by more than 2 s) or if the scheduler exited.

Running the two analysis scripts on `results/final-20261210-175044` reproduces `analysis.md` and the report's figures exactly.

Tips for a VM:
- Close other applications inside the guest.
- Keep the host awake and plugged in.
- In VirtualBox, the paravirtualization interface "KVM" froze this guest under load; "None" works.

## Attribution

- **Upstream code:** `build_latency` is derived from the `scx_simple` example scheduler in the Linux kernel (`tools/sched_ext/`), by Meta Platforms, Tejun Heo and David Vernet, licensed under GPL-2.0. The unmodified files are in `upstream/`, and `upstream/build_latency.patch` shows every change.
- **My additions:** cgroup classification, fixed reservation, bounded borrowing and reclaim, the pinned-task and starvation rules, the statistics, the test harness, the latency probe, and the evaluation and analysis scripts.
- **AI tools:** Anthropic's Claude Code and OpenAI's Codex CLI assisted with coding, debugging, analysis and writing. I chose the direction, ran and verified all experiments, and am responsible for the results.
- **Report template:** the USENIX LaTeX template (`report/usenix2019_v3.sty`).

## License

GPL-2.0 (see `LICENSE`), the same as the upstream code it is derived from.
