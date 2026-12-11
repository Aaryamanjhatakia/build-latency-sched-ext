# Evaluation summary (2026-12-10 19:15)

Probe: period 10000 us, work 1000 us. Build: 10 clean libbpf builds, make -j4, warm page cache. Reserved CPUs: 0,1 (-r 0x3). Rounds: 10. Values are medians across valid rounds.

| config | runs | build wall s | vs eevdf | CPU busy % | p50 us | p95 us | p99 us | p99.9 us | max us | miss % |
|---|---|---|---|---|---|---|---|---|---|---|
| idle | 10 | - | - | 3.5 | 613 | 843 | 1044 | 1575 | 2825 | 0.00 |
| eevdf | 10 | 23.4 | 1.00x | 79.0 | 719 | 3295 | 4830 | 7558 | 12346 | 0.22 |
| scx | 10 | 18.4 | 0.78x | 75.4 | 754 | 6366 | 11013 | 16061 | 17895 | 4.39 |
| static | 10 | 29.5 | 1.26x | 52.5 | 538 | 1176 | 1712 | 2645 | 3695 | 0.00 |
| reserve | 10 | 29.4 | 1.26x | 52.4 | 642 | 1132 | 1664 | 2581 | 3740 | 0.00 |
| borrow | 10 | 16.7 | 0.71x | 75.7 | 650 | 1503 | 2671 | 3391 | 4319 | 0.00 |

Runs excluded: round 4 borrow attempt 1: vm_paused, round 8 eevdf attempt 1: vm_paused
