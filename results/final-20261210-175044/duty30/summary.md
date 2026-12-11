# Evaluation summary (2026-12-10 20:08)

Probe: period 10000 us, work 3000 us. Build: 10 clean libbpf builds, make -j4, warm page cache. Reserved CPUs: 0,1 (-r 0x3). Rounds: 3. Values are medians across valid rounds.

| config | runs | build wall s | vs eevdf | CPU busy % | p50 us | p95 us | p99 us | p99.9 us | max us | miss % |
|---|---|---|---|---|---|---|---|---|---|---|
| eevdf | 3 | 26.1 | 1.00x | 81.9 | 594 | 2568 | 3736 | 5361 | 7117 | 2.51 |
| static | 3 | 34.5 | 1.32x | 58.5 | 544 | 1156 | 1743 | 2698 | 3028 | 0.00 |
| reserve | 3 | 34.9 | 1.34x | 58.7 | 687 | 1113 | 1650 | 2151 | 3088 | 0.00 |
| borrow | 3 | 19.1 | 0.73x | 80.0 | 722 | 1361 | 2586 | 3155 | 3505 | 0.00 |

Runs excluded: round 2 borrow attempt 1: vm_paused
