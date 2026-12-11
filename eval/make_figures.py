#!/usr/bin/env python3
"""Figures for the final report from Logs/final-20261210-175044 (main + sweeps)."""
import csv, math, sys
from pathlib import Path
import numpy as np
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

D = Path(sys.argv[1]); OUT = Path(sys.argv[2]); OUT.mkdir(parents=True, exist_ok=True)
CFG = ["idle", "eevdf", "scx", "static", "reserve", "borrow"]
LABEL = {"idle": "idle (no build)", "eevdf": "EEVDF", "scx": "sched_ext, no reservation",
         "static": "static cpuset", "reserve": "reserve", "borrow": "reserve + borrow"}
COLOR = dict(zip(CFG, ["#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac", "#008a17"]))
COLOR["idle"] = "#9c9c9c"
MARK = {"idle": "o", "eevdf": "s", "scx": "X", "static": "^", "reserve": "D", "borrow": "o"}
TXT, TXT2, GRID = "#191919", "#666666", "#e6e6e6"
plt.rcParams.update({"font.family": "serif", "font.serif": ["Nimbus Roman", "Times New Roman", "DejaVu Serif"],
                     "font.size": 8, "axes.edgecolor": TXT2, "axes.labelcolor": TXT, "xtick.color": TXT2,
                     "ytick.color": TXT2, "axes.spines.top": False, "axes.spines.right": False,
                     "axes.linewidth": 0.6, "pdf.fonttype": 42, "lines.linewidth": 2})

def rows(sub):
    return [r for r in csv.DictReader(open(D / sub / "results.csv")) if r["status"] == "ok"]
main = rows("main")
W = 3.33  # one USENIX column, inches

# Fig 1: the trade-off. One point per round, plus the mean.
fig, ax = plt.subplots(figsize=(W, 2.35))
for c in CFG[1:]:
    rs = [r for r in main if r["config"] == c]
    x = np.array([float(r["build_wall_s"]) for r in rs]); y = np.array([float(r["p99_us"]) / 1000 for r in rs])
    ax.scatter(x, y, s=12, marker=MARK[c], color=COLOR[c], alpha=0.35, linewidths=0)
    ax.scatter(x.mean(), y.mean(), s=46, marker=MARK[c], color=COLOR[c], edgecolors="white", linewidths=1.2, zorder=3)
    off = {"eevdf": (6, 4), "scx": (7, -3), "static": (-6, 8), "reserve": (-6, -12), "borrow": (7, 3)}[c]
    ax.annotate(LABEL[c], (x.mean(), y.mean()), xytext=off, textcoords="offset points", color=TXT, fontsize=7.5,
                ha="right" if c in ("static", "reserve") else "left")
idle = np.mean([float(r["p99_us"]) / 1000 for r in main if r["config"] == "idle"])
ax.axhline(idle, color=TXT2, lw=0.8, ls=(0, (3, 2)))
ax.text(15.2, idle + 0.25, f"idle probe alone: {idle:.1f} ms", color=TXT2, fontsize=7)
ax.set_xlabel("Build wall time (s, lower is better)"); ax.set_ylabel("Probe p99 wakeup lateness (ms)")
ax.set_xlim(15, 31.5); ax.set_ylim(0, 13); ax.grid(True, color=GRID, lw=0.5); ax.set_axisbelow(True)
fig.tight_layout(pad=0.3); fig.savefig(OUT / "tradeoff.pdf"); fig.savefig(OUT / "tradeoff.png", dpi=200); plt.close(fig)

# Fig 2: CCDF of lateness, all samples pooled across the 10 rounds.
fig, ax = plt.subplots(figsize=(W, 2.15))
for c in CFG:
    s = np.concatenate([np.loadtxt(D / "main" / f"r{r['round']}-{c}-a{r['attempt']}" / "lateness_us.txt", ndmin=1)
                        for r in main if r["config"] == c]) / 1000
    s.sort(); p = 1 - np.arange(len(s)) / len(s)
    ax.step(s, p, where="post", color=COLOR[c], lw=1.4 if c != "idle" else 1.0,
            ls="-" if c != "idle" else (0, (3, 2)), label=LABEL[c])
ax.set_xscale("log"); ax.set_yscale("log"); ax.set_xlim(0.3, 40); ax.set_ylim(1e-4, 1)
ax.axvline(9, color=TXT2, lw=0.6, ls=":"); ax.text(9.4, 0.25, "miss threshold\n(~9 ms)", color=TXT2, fontsize=6.5)
ax.set_xlabel("Wakeup lateness (ms, log)"); ax.set_ylabel("Fraction of wakeups later (log)")
ax.grid(True, which="major", color=GRID, lw=0.5); ax.set_axisbelow(True)
ax.legend(fontsize=6.5, frameon=False, loc="lower left", handlelength=1.8)
fig.tight_layout(pad=0.3); fig.savefig(OUT / "ccdf.pdf"); fig.savefig(OUT / "ccdf.png", dpi=200); plt.close(fig)

# Fig 3: per-CPU busy % (reserved CPUs 0-1 vs build CPUs 2-3).
cfgs = ["eevdf", "static", "reserve", "borrow"]
fig, ax = plt.subplots(figsize=(W, 1.75))
bw = 0.19
for i, c in enumerate(cfgs):
    per = np.array([[float(v) for v in r["cpu_busy_per_cpu"].split(";")] for r in main if r["config"] == c]).mean(0)
    xs = np.arange(4) + (i - 1.5) * (bw + 0.02)
    ax.bar(xs, per, width=bw, color=COLOR[c], label=LABEL[c], edgecolor="white", linewidth=0.5)
ax.set_xticks(range(4)); ax.set_xticklabels(["CPU 0\n(reserved)", "CPU 1\n(reserved)", "CPU 2", "CPU 3"])
ax.set_ylabel("Busy %"); ax.set_ylim(0, 100); ax.grid(True, axis="y", color=GRID, lw=0.5); ax.set_axisbelow(True)
ax.legend(fontsize=6.5, frameon=False, ncol=4, loc="upper center", bbox_to_anchor=(0.5, 1.2), handlelength=1)
fig.tight_layout(pad=0.3); fig.savefig(OUT / "percpu.pdf"); fig.savefig(OUT / "percpu.png", dpi=200); plt.close(fig)
print("ok", sorted(p.name for p in OUT.iterdir()))
