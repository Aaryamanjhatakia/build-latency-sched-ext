# Evaluation summary (2026-12-10 19:41)

Probe: period 10000 us, work 1000 us. Build: 10 clean libbpf builds, make -j8, warm page cache. Reserved CPUs: 0,1 (-r 0x3). Rounds: 3. Values are medians across valid rounds.

| config | runs | build wall s | vs eevdf | CPU busy % | p50 us | p95 us | p99 us | p99.9 us | max us | miss % |
|---|---|---|---|---|---|---|---|---|---|---|
| eevdf | 3 | 25.3 | 1.00x | 71.5 | 878 | 4727 | 6532 | 9068 | 11056 | 1.06 |
| static | 3 | 29.3 | 1.16x | 53.2 | 688 | 1207 | 1658 | 2432 | 3918 | 0.00 |
| reserve | 3 | 29.7 | 1.17x | 53.6 | 728 | 1230 | 1845 | 2839 | 4892 | 0.00 |
| borrow | 3 | 16.3 | 0.64x | 74.7 | 673 | 1382 | 2397 | 3221 | 4285 | 0.00 |

Runs excluded: round 1 static attempt 1: vm_paused
