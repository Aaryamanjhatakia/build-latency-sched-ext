#!/bin/bash
# Final evaluation for the report (run with sudo). Writes everything under
# ~/os-project/Logs/final-<timestamp>/:
#   main/    10 interleaved rounds x 6 configs (the dataset for the hypothesis tests)
#   j8/      sensitivity: build parallelism make -j8 (3 rounds)
#   duty30/  sensitivity: foreground duty cycle 30% (3 ms work per 10 ms) (3 rounds)
#   res1/    sensitivity: reservation size 1 CPU (-r 0x1) (3 rounds)
set -u
HERE=$(cd "$(dirname "$0")" && pwd)
OUT=$(dirname "$HERE")/Logs/final-$(date +%Y%m%d-%H%M%S)
EVAL="python3 $HERE/eval_build_latency.py"
SWEEP="eevdf,static,reserve,borrow"
echo "final evaluation output: $OUT"
$EVAL --rounds 10 --configs idle,eevdf,scx,static,reserve,borrow --out "$OUT/main" || exit 1
$EVAL --rounds 3 --configs $SWEEP --jobs 8 --out "$OUT/j8" || exit 1
$EVAL --rounds 3 --configs $SWEEP --work-us 3000 --out "$OUT/duty30" || exit 1
$EVAL --rounds 3 --configs $SWEEP --reserve-mask 0x1 --out "$OUT/res1" || exit 1
[ -n "${SUDO_UID:-}" ] && chown "$SUDO_UID:${SUDO_GID:-$SUDO_UID}" "$OUT"
echo "ALL DONE: $OUT"
echo "sched_ext state: $(cat /sys/kernel/sched_ext/state)"
