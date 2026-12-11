/* SPDX-License-Identifier: GPL-2.0 */
/*
 * Copyright (c) 2022 Meta Platforms, Inc. and affiliates.
 * Copyright (c) 2022 Tejun Heo <tj@kernel.org>
 * Copyright (c) 2022 David Vernet <dvernet@meta.com>
 */
#include <fcntl.h>
#include <linux/magic.h>
#include <sys/stat.h>
#include <sys/vfs.h>
#include <stdio.h>
#include <unistd.h>
#include <signal.h>
#include <assert.h>
#include <libgen.h>
#include <bpf/bpf.h>
#include <scx/common.h>
#include "scx_simple.h"
#include "scx_simple.bpf.skel.h"

const char help_fmt[] =
"A simple sched_ext scheduler.\n"
"\n"
"See the top-level comment in .bpf.c for more details.\n"
"\n"
"Usage: %s [-f] [-v] [-F DIR] [-B DIR] [-w COMM] [-r HEXMASK] [-b]\n"
"\n"
"  -f            Use FIFO scheduling instead of weighted vtime scheduling\n"
"  -F DIR        Foreground cgroup v2 directory (exact membership)\n"
"  -B DIR        Build cgroup v2 directory (exact membership)\n"
"  -w COMM       Report matching PIDs by class and build run counts by CPU\n"
"  -r HEXMASK    Reserve online CPUs by bit mask (0x3 for CPUs 0-1, default off)\n"
"  -b            Let build tasks borrow idle reserved CPUs; foreground reclaims\n"
"                them at wakeup (requires -r)\n"
"  -v            Print libbpf debug messages\n"
"  -h            Display this help and exit\n";

static bool verbose;
static volatile int exit_req;

static int libbpf_print_fn(enum libbpf_print_level level, const char *format, va_list args)
{
	if (level == LIBBPF_DEBUG && !verbose)
		return 0;
	return vfprintf(stderr, format, args);
}

static void sigint_handler(int simple)
{
	exit_req = 1;
}

static bool read_cgroup_id(const char *path, u64 *id)
{
	struct statfs fs;
	struct stat st;
	int fd = open(path, O_RDONLY | O_DIRECTORY | O_CLOEXEC);

	if (fd < 0) {
		perror(path);
		return false;
	}
	if (fstatfs(fd, &fs) || fstat(fd, &st)) {
		perror(path);
		close(fd);
		return false;
	}
	close(fd);
	if (fs.f_type != CGROUP2_SUPER_MAGIC) {
		fprintf(stderr, "%s must be a cgroup v2 directory\n", path);
		return false;
	}
	*id = st.st_ino;
	return true;
}

static void read_stats(struct scx_simple *skel, __u64 *stats, __u64 *percpu, int nr_cpus)
{
	__u64 cnts[nr_cpus];
	__u32 idx;

	memset(stats, 0, sizeof(stats[0]) * SIMPLE_NR_STATS);
	memset(percpu, 0, sizeof(percpu[0]) * SIMPLE_NR_STATS * nr_cpus);

	for (idx = 0; idx < SIMPLE_NR_STATS; idx++) {
		int ret, cpu;

		ret = bpf_map_lookup_elem(bpf_map__fd(skel->maps.stats),
					  &idx, cnts);
		if (ret < 0)
			continue;
		memcpy(&percpu[idx * nr_cpus], cnts, sizeof(cnts));
		for (cpu = 0; cpu < nr_cpus; cpu++)
			stats[idx] += cnts[cpu];
	}
}

static void print_percpu(const char *name, const __u64 *percpu, int idx, int nr_cpus)
{
	printf(" %s=", name);
	for (int cpu = 0; cpu < nr_cpus; cpu++)
		printf("%s%llu", cpu ? "," : "", percpu[idx * nr_cpus + cpu]);
}

int main(int argc, char **argv)
{
	struct scx_simple *skel;
	struct bpf_link *link;
	__u32 opt;
	__u64 ecode;

	libbpf_set_print(libbpf_print_fn);
	signal(SIGINT, sigint_handler);
	signal(SIGTERM, sigint_handler);
restart:
	optind = 1;
	skel = SCX_OPS_OPEN(simple_ops, scx_simple);

	while ((opt = getopt(argc, argv, "fvhbF:B:w:r:")) != -1) {
		switch (opt) {
		case 'f':
			skel->rodata->fifo_sched = true;
			break;
		case 'b':
			skel->rodata->borrow = true;
			break;
		case 'r': {
			const char *digits = optarg + (strncasecmp(optarg, "0x", 2) == 0 ? 2 : 0);
			u64 bits;

			errno = 0;
			bits = strtoull(digits, NULL, 16);
			if (!*digits || digits[strspn(digits, "0123456789abcdefABCDEF")] || errno) {
				fprintf(stderr, "Expected a 64-bit hexadecimal CPU mask\n");
				return 1;
			}
			skel->rodata->reserved_bits = bits;
			break;
		}
		case 'F':
			if (!read_cgroup_id(optarg, &skel->rodata->foreground_id))
				return 1;
			break;
		case 'B':
			if (!read_cgroup_id(optarg, &skel->rodata->build_id))
				return 1;
			break;
		case 'w':
			if (!*optarg || strlen(optarg) >= sizeof(skel->rodata->watch_comm)) {
				fprintf(stderr, "Task name must be 1 to %zu bytes\n",
					sizeof(skel->rodata->watch_comm) - 1);
				return 1;
			}
			strcpy(skel->rodata->watch_comm, optarg);
			break;
		case 'v':
			verbose = true;
			break;
		default:
			fprintf(stderr, help_fmt, basename(argv[0]));
			return opt != 'h';
		}
	}

	if (skel->rodata->foreground_id &&
	    skel->rodata->foreground_id == skel->rodata->build_id) {
		fprintf(stderr, "Foreground and build cgroups must be distinct\n");
		return 1;
	}
	if (skel->rodata->borrow && !skel->rodata->reserved_bits) {
		fprintf(stderr, "-b requires -r\n");
		return 1;
	}
	if (skel->rodata->reserved_bits)
		skel->struct_ops.simple_ops->flags |= SCX_OPS_ENQ_LAST | SCX_OPS_ENQ_EXITING;
	SCX_OPS_LOAD(skel, simple_ops, scx_simple, uei);
	link = SCX_OPS_ATTACH(skel, simple_ops, scx_simple);

	int nr_cpus = libbpf_num_possible_cpus();
	assert(nr_cpus > 0);
	__u64 percpu[SIMPLE_NR_STATS * nr_cpus];

	while (!exit_req && !UEI_EXITED(skel, uei)) {
		__u64 stats[SIMPLE_NR_STATS];

		read_stats(skel, stats, percpu, nr_cpus);
		printf("local=%llu global=%llu foreground_runs=%llu build_runs=%llu unrelated_runs=%llu",
		       stats[STAT_LOCAL], stats[STAT_GLOBAL], stats[STAT_CLASS_BASE + CLASS_FOREGROUND],
		       stats[STAT_CLASS_BASE + CLASS_BUILD], stats[STAT_CLASS_BASE + CLASS_UNRELATED]);
		if (skel->rodata->watch_comm[0]) {
			printf(" comm=%s foreground_pid=%u build_pid=%u unrelated_pid=%u",
			       skel->rodata->watch_comm,
			       skel->bss->watched_pid[CLASS_FOREGROUND],
			       skel->bss->watched_pid[CLASS_BUILD],
			       skel->bss->watched_pid[CLASS_UNRELATED]);
			print_percpu("build_cpu_runs", percpu, STAT_WATCHED_BUILD, nr_cpus);
		}
		if (skel->rodata->reserved_bits) {
			print_percpu("disp_calls", percpu, STAT_DISP_CALLS, nr_cpus);
			print_percpu("disp_turn", percpu, STAT_DISP_TURN, nr_cpus);
			print_percpu("disp_pref", percpu, STAT_DISP_PREFERRED, nr_cpus);
			print_percpu("disp_shared", percpu, STAT_DISP_SHARED, nr_cpus);
			print_percpu("disp_fg_borrow", percpu, STAT_DISP_FG_BORROW, nr_cpus);
			print_percpu("disp_none", percpu, STAT_DISP_NONE, nr_cpus);
			print_percpu("guard_fire", percpu, STAT_GUARD_FIRE, nr_cpus);
			print_percpu("disp_guard", percpu, STAT_DISP_GUARD, nr_cpus);
			print_percpu("ticks", percpu, STAT_TICKS, nr_cpus);
			print_percpu("pinned_preempt", percpu, STAT_PINNED_PREEMPT, nr_cpus);
			print_percpu("pinned_local", percpu, STAT_PINNED_LOCAL, nr_cpus);
		}
		if (skel->rodata->borrow) {
			print_percpu("borrow_wake", percpu, STAT_BORROW_WAKE, nr_cpus);
			print_percpu("borrow_kick", percpu, STAT_BORROW_KICK, nr_cpus);
			print_percpu("borrow_disp", percpu, STAT_BORROW_DISP, nr_cpus);
			print_percpu("borrow_runs", percpu, STAT_BORROW_RUNS, nr_cpus);
			print_percpu("reclaim", percpu, STAT_RECLAIM, nr_cpus);
			print_percpu("reclaim_self", percpu, STAT_RECLAIM_SELF, nr_cpus);
		}
		putchar('\n');
		fflush(stdout);
		sleep(1);
	}

	bpf_link__destroy(link);
	ecode = UEI_REPORT(skel, uei);
	scx_simple__destroy(skel);

	if (UEI_ECODE_RESTART(ecode))
		goto restart;
	return 0;
}
