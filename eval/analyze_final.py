#!/usr/bin/env python3
"""Pre-registered analysis of the final evaluation (see OS_Project_Log.md, Dec 10 2026).

Unit = one round. Paired log-ratio per round; effect = geometric-mean ratio with a
95% t CI; two-sided paired t-test and exact Wilcoxon signed-rank; Holm correction
within the primary family and within the secondary family."""
import csv, math, sys
from pathlib import Path
import numpy as np
from scipy import stats

D = Path(sys.argv[1])

def load(sub):
    by = {}
    for r in csv.DictReader(open(D / sub / "results.csv")):
        if r["status"] == "ok":
            by.setdefault(int(r["round"]), {})[r["config"]] = r
    return by

def compare(by, a, b, key):
    x = np.array([math.log(float(d[a][key]) / float(d[b][key])) for d in by.values() if a in d and b in d])
    n = len(x); m = x.mean(); se = x.std(ddof=1) / math.sqrt(n)
    tcrit = stats.t.ppf(0.975, n - 1)
    t_p = stats.ttest_1samp(x, 0).pvalue
    w_p = stats.wilcoxon(x, method="exact").pvalue
    d = m / x.std(ddof=1)
    return dict(a=a, b=b, key=key, n=n, ratio=math.exp(m), lo=math.exp(m - tcrit * se),
                hi=math.exp(m + tcrit * se), t_p=t_p, w_p=w_p, dz=d,
                wins=int((x < 0).sum()))

def holm(rows, col):
    order = sorted(range(len(rows)), key=lambda i: rows[i][col])
    m, run = len(rows), 0.0
    for rank, i in enumerate(order):
        run = max(run, min(1.0, (m - rank) * rows[i][col]))
        rows[i][col + "_holm"] = run

main = load("main")
primary = [compare(main, "borrow", "eevdf", "p99_us"), compare(main, "borrow", "static", "build_wall_s")]
secondary = [compare(main, *c) for c in [
    ("borrow", "static", "p99_us"), ("borrow", "reserve", "p99_us"), ("reserve", "eevdf", "p99_us"),
    ("scx", "eevdf", "p99_us"), ("borrow", "eevdf", "build_wall_s"), ("borrow", "scx", "build_wall_s"),
    ("reserve", "static", "build_wall_s"), ("borrow", "eevdf", "p95_us"), ("borrow", "static", "p95_us")]]
for fam in (primary, secondary):
    holm(fam, "t_p"); holm(fam, "w_p")

def table(name, fam):
    print(f"\n### {name}\n")
    print("| comparison | metric | n | ratio a/b | 95% CI | a lower in | t p (Holm) | Wilcoxon p (Holm) | d_z |")
    print("|---|---|---|---|---|---|---|---|---|")
    for r in fam:
        print(f"| {r['a']} vs {r['b']} | {r['key']} | {r['n']} | {r['ratio']:.3f} | [{r['lo']:.3f}, {r['hi']:.3f}] | "
              f"{r['wins']}/{r['n']} | {r['t_p']:.2g} ({r['t_p_holm']:.2g}) | {r['w_p']:.2g} ({r['w_p_holm']:.2g}) | {r['dz']:.1f} |")

table("Primary (main, 10 rounds)", primary)
table("Secondary (main, 10 rounds)", secondary)

print("\n### Per-config mean ± 95% CI (main) and pooled deadline misses\n")
print("| config | n | p99 ms | p95 ms | build s | CPU busy % | per-CPU busy % (0;1;2;3) | misses / periods |")
print("|---|---|---|---|---|---|---|---|")
for cfg in ["idle", "eevdf", "scx", "static", "reserve", "borrow"]:
    rs = [d[cfg] for d in main.values() if cfg in d]
    def ci(key, scale=1.0):
        v = np.array([float(r[key]) / scale for r in rs if r[key] != ""])
        if not len(v): return "-"
        h = stats.t.ppf(0.975, len(v) - 1) * v.std(ddof=1) / math.sqrt(len(v))
        return f"{v.mean():.2f} ± {h:.2f}"
    per = np.array([[float(x) for x in r["cpu_busy_per_cpu"].split(";")] for r in rs]).mean(0)
    mi = sum(int(r["misses"]) for r in rs); pe = sum(int(r["periods"]) for r in rs)
    print(f"| {cfg} | {len(rs)} | {ci('p99_us', 1000)} | {ci('p95_us', 1000)} | {ci('build_wall_s')} | "
          f"{ci('cpu_busy_pct')} | {';'.join(f'{p:.0f}' for p in per)} | {mi}/{pe} ({100*mi/pe:.3f}%) |")

print("\n### Sensitivity sweeps (3 rounds each; descriptive, geometric-mean ratio vs eevdf and static)\n")
print("| sweep | config | p99 ms (median) | build s (median) | p99 vs eevdf | build vs static | misses/periods |")
print("|---|---|---|---|---|---|---|")
for sub in ["j8", "duty30", "res1"]:
    by = load(sub)
    for cfg in ["eevdf", "static", "reserve", "borrow"]:
        rs = [d[cfg] for d in by.values() if cfg in d]
        p99 = np.median([float(r["p99_us"]) for r in rs]) / 1000
        bw = np.median([float(r["build_wall_s"]) for r in rs])
        g = lambda a, b, k: math.exp(np.mean([math.log(float(d[a][k]) / float(d[b][k])) for d in by.values() if a in d and b in d]))
        mi = sum(int(r["misses"]) for r in rs); pe = sum(int(r["periods"]) for r in rs)
        print(f"| {sub} | {cfg} | {p99:.2f} | {bw:.1f} | {g(cfg,'eevdf','p99_us'):.2f} | {g(cfg,'static','build_wall_s'):.2f} | {mi}/{pe} |")
