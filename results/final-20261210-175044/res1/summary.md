# Evaluation summary (2026-12-10 20:14)

Probe: period 10000 us, work 1000 us. Build: 10 clean libbpf builds, make -j4, warm page cache. Reserved CPUs: 0 (-r 0x1). Rounds: 3. Values are medians across valid rounds.

| config | runs | build wall s | vs eevdf | CPU busy % | p50 us | p95 us | p99 us | p99.9 us | max us | miss % |
|---|---|---|---|---|---|---|---|---|---|---|
| eevdf | 3 | 23.5 | 1.00x | 78.7 | 837 | 3250 | 4737 | 7077 | 8180 | 0.24 |
| static | 3 | 27.7 | 1.18x | 72.2 | 582 | 1026 | 1820 | 2652 | 3745 | 0.00 |
| reserve | 3 | 29.5 | 1.26x | 72.9 | 744 | 1288 | 2309 | 3970 | 5935 | 0.00 |
| borrow | 3 | 18.6 | 0.79x | 76.8 | 456 | 1594 | 2961 | 4275 | 5078 | 0.00 |
