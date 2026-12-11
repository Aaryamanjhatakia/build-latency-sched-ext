// SPDX-License-Identifier: GPL-2.0
/*
 * latency_probe: a periodic "interactive" foreground task.
 *
 * Every PERIOD it wakes at an absolute CLOCK_MONOTONIC deadline, does WORK of
 * CPU work and goes back to sleep. For every period it records:
 *   lateness = time it actually started running - time it asked to wake
 * and counts a deadline miss when the work did not finish before the next
 * period began. Periods skipped entirely because the task was too late also
 * count as misses.
 *
 * It runs until SIGTERM/SIGINT (or -d seconds), then prints one summary line
 * of key=value pairs and optionally writes every lateness sample (us) to -o.
 * It also reports how far CLOCK_REALTIME advanced beyond CLOCK_MONOTONIC: a
 * large value means the whole VM was paused (the guest's clocks stop, then
 * the wall clock is stepped forward on resume).
 */
#define _GNU_SOURCE
#include <errno.h>
#include <getopt.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>

static volatile sig_atomic_t stop;

static void on_signal(int sig)
{
	(void)sig;
	stop = 1;
}

static int64_t now_ns(clockid_t clk)
{
	struct timespec ts;

	clock_gettime(clk, &ts);
	return (int64_t)ts.tv_sec * 1000000000LL + ts.tv_nsec;
}

static struct timespec to_ts(int64_t ns)
{
	struct timespec ts = { ns / 1000000000LL, ns % 1000000000LL };

	return ts;
}

static int cmp_i64(const void *a, const void *b)
{
	int64_t x = *(const int64_t *)a, y = *(const int64_t *)b;

	return (x > y) - (x < y);
}

static double pct(const int64_t *sorted, size_t n, double p)
{
	size_t i;

	if (!n)
		return 0;
	i = (size_t)(p / 100.0 * (double)(n - 1) + 0.5);
	return sorted[i < n ? i : n - 1] / 1000.0;	/* ns -> us */
}

int main(int argc, char **argv)
{
	int64_t period = 10000000, work = 1000000, duration = 0;
	const char *out = NULL;
	int64_t *lat = NULL;
	size_t n = 0, cap = 0;
	uint64_t misses = 0, skipped = 0;
	int64_t mono0, real0, next, end_at = 0, sum = 0;
	struct sigaction sa;
	int opt;

	while ((opt = getopt(argc, argv, "p:w:d:o:")) != -1) {
		switch (opt) {
		case 'p': period = atoll(optarg) * 1000; break;	/* us */
		case 'w': work = atoll(optarg) * 1000; break;	/* us */
		case 'd': duration = atoll(optarg) * 1000000000LL; break;	/* s */
		case 'o': out = optarg; break;
		default:
			fprintf(stderr, "usage: %s [-p period_us] [-w work_us] [-d seconds] [-o samples_file]\n",
				argv[0]);
			return 2;
		}
	}
	if (period <= 0 || work < 0 || work >= period) {
		fprintf(stderr, "need 0 <= work < period\n");
		return 2;
	}

	memset(&sa, 0, sizeof(sa));
	sa.sa_handler = on_signal;
	sigaction(SIGTERM, &sa, NULL);
	sigaction(SIGINT, &sa, NULL);

	mono0 = now_ns(CLOCK_MONOTONIC);
	real0 = now_ns(CLOCK_REALTIME);
	if (duration)
		end_at = mono0 + duration;
	next = mono0 + period;

	while (!stop) {
		struct timespec ts = to_ts(next);
		int64_t woke, done, l;
		int err;

		err = clock_nanosleep(CLOCK_MONOTONIC, TIMER_ABSTIME, &ts, NULL);
		if (err == EINTR || stop)
			break;
		woke = now_ns(CLOCK_MONOTONIC);
		l = woke - next;
		if (n == cap) {
			cap = cap ? cap * 2 : 65536;
			lat = realloc(lat, cap * sizeof(*lat));
			if (!lat) {
				perror("realloc");
				return 1;
			}
		}
		lat[n++] = l;
		sum += l;

		/* The "interactive" work: spin for @work of CPU-visible time. */
		while (now_ns(CLOCK_MONOTONIC) - woke < work)
			;
		done = now_ns(CLOCK_MONOTONIC);
		if (done > next + period)
			misses++;
		next += period;
		/* Periods that already passed are skipped and counted as misses. */
		while (next <= done) {
			next += period;
			skipped++;
			misses++;
		}
		if (end_at && done >= end_at)
			break;
	}

	{
		int64_t mono = now_ns(CLOCK_MONOTONIC) - mono0;
		int64_t real = now_ns(CLOCK_REALTIME) - real0;
		uint64_t periods = n + skipped;

		if (out) {
			FILE *f = fopen(out, "w");

			if (f) {
				for (size_t i = 0; i < n; i++)
					fprintf(f, "%.1f\n", lat[i] / 1000.0);
				fclose(f);
			}
		}
		qsort(lat, n, sizeof(*lat), cmp_i64);
		printf("samples=%zu periods=%llu period_us=%lld work_us=%lld "
		       "mean_us=%.1f p50_us=%.1f p95_us=%.1f p99_us=%.1f p999_us=%.1f max_us=%.1f "
		       "misses=%llu skipped=%llu miss_pct=%.3f elapsed_s=%.2f wall_minus_mono_s=%.2f\n",
		       n, (unsigned long long)periods, (long long)(period / 1000),
		       (long long)(work / 1000), n ? sum / 1000.0 / n : 0.0,
		       pct(lat, n, 50), pct(lat, n, 95), pct(lat, n, 99), pct(lat, n, 99.9),
		       n ? lat[n - 1] / 1000.0 : 0.0,
		       (unsigned long long)misses, (unsigned long long)skipped,
		       periods ? 100.0 * misses / periods : 0.0,
		       mono / 1e9, (real - mono) / 1e9);
	}
	free(lat);
	return 0;
}
