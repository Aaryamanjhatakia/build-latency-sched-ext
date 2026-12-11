#!/bin/bash
# Build build_latency and the latency probe from a clean kernel source tree.
#
# Usage: scripts/setup.sh [KERNEL_SOURCE_TARBALL]
#   default tarball: /usr/src/linux-source-7.0.0.tar.bz2 (Ubuntu package linux-source-7.0.0)
#
# Extracts the parts of the tree that sched_ext and libbpf need into
# ./linux-source-7.0.0 (not tracked by git), copies in the build_latency
# sources, and builds:
#   linux-source-7.0.0/tools/sched_ext/build/bin/scx_simple   (the scheduler)
#   eval/latency_probe                                       (the foreground probe)
# No root needed. Requires: clang, llvm, gcc, make, libelf-dev, zlib1g-dev.
set -euo pipefail
REPO=$(cd "$(dirname "$0")/.." && pwd)
TARBALL=${1:-/usr/src/linux-source-7.0.0.tar.bz2}
TREE=$REPO/linux-source-7.0.0
SCX=$TREE/tools/sched_ext

if [ ! -d "$SCX" ]; then
    [ -f "$TARBALL" ] || { echo "missing $TARBALL (sudo apt install linux-source-7.0.0)"; exit 1; }
    echo "extracting kernel tools from $TARBALL ..."
    tar -xjf "$TARBALL" -C "$REPO" --wildcards \
        'linux-source-7.0.0/tools/*' 'linux-source-7.0.0/include/*' \
        'linux-source-7.0.0/scripts/*' 'linux-source-7.0.0/arch/x86/include/*' \
        'linux-source-7.0.0/kernel/bpf/*'
fi

echo "installing build_latency sources into $SCX ..."
cp "$REPO"/scheduler/{scx_simple.bpf.c,scx_simple.c,scx_simple.h,test_build_latency.py} "$SCX"/
# Rebuild the BPF object when the shared header changes.
grep -q '^$(SCXOBJ_DIR)/scx_simple.bpf.o: scx_simple.h' "$SCX/Makefile" ||
    printf '\n$(SCXOBJ_DIR)/scx_simple.bpf.o: scx_simple.h\n' >> "$SCX/Makefile"

echo "building the scheduler (a few minutes the first time) ..."
make -C "$SCX" -j"$(nproc)" scx_simple
echo "building the latency probe ..."
gcc -O2 -Wall -o "$REPO/eval/latency_probe" "$REPO/eval/latency_probe.c"

echo
echo "done:"
echo "  scheduler: $SCX/build/bin/scx_simple"
echo "  probe:     $REPO/eval/latency_probe"
