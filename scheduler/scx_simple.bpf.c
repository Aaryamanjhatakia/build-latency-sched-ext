/* SPDX-License-Identifier: GPL-2.0 */
/*
 * build_latency uses weighted vtime or FIFO order within each dispatch queue.
 * With a fixed reservation, reserved CPUs consume foreground work first.
 *
 * Copyright (c) 2022 Meta Platforms, Inc. and affiliates.
 * Copyright (c) 2022 Tejun Heo <tj@kernel.org>
 * Copyright (c) 2022 David Vernet <dvernet@meta.com>
 */
#include <scx/common.bpf.h>
#include "scx_simple.h"

char _license[] SEC("license") = "GPL";

const volatile bool fifo_sched;
const volatile u64 foreground_id, build_id;
const volatile char watch_comm[TASK_COMM_LEN];
u32 watched_pid[SIMPLE_NR_CLASSES];

static u64 vtime_now;
UEI_DEFINE(uei);

enum {
	SHARED_DSQ,
	FOREGROUND_DSQ,
	BUILD_DSQ,
};

const volatile u64 reserved_bits;
const volatile bool borrow;	/* -b: builds may borrow idle reserved CPUs */
private(CPUS) struct bpf_cpumask __kptr *reserved_cpus;
private(CPUS) struct bpf_cpumask __kptr *build_cpus;

/* Reserved CPUs prefer foreground, but periodically serve shared work
 * (including tasks pinned to a reserved CPU) even under sustained load.
 * Non-reserved CPUs alternate build and shared work.
 */
#define FOREGROUND_BURST 4
struct {
	__uint(type, BPF_MAP_TYPE_PERCPU_ARRAY);
	__type(key, u32);
	__type(value, u32);
	__uint(max_entries, 1);
} preferred_runs SEC(".maps");

/* Starvation guard. On a reserved CPU, shared work (unrelated tasks and pinned
 * builds, including tasks that can run only on this CPU) must not wait longer
 * than SHARED_WAIT_MAX behind foreground work, however long foreground slices
 * actually last. ops.tick() ends the running foreground slice once the bound
 * is exceeded and simple_dispatch() then serves SHARED_DSQ first.
 */
#define SHARED_WAIT_MAX (100ULL * 1000 * 1000)	/* 100 ms */
/* A task that can run only on one reserved CPU always goes straight to that
 * CPU's local DSQ, so it runs at the CPU's next switch instead of competing
 * for SHARED_DSQ turns. It also preempts the running task, at most once per
 * PINNED_GAP per CPU. Neither depends on the tick, which runs late on the test
 * VM under load. Trade-off: a CPU-bound task pinned to a reserved CPU can take
 * up to about half of it; unpinned shared work keeps the 1-in-5 share.
 */
#define PINNED_GAP (4ULL * SCX_SLICE_DFL)	/* 80 ms */
struct guard_state {
	u64 last_shared;	/* last time SHARED_DSQ was served or found empty */
	u64 last_pinned;	/* last pinned-task preemption of this CPU */
	bool force_shared;	/* next dispatch must try SHARED_DSQ first */
};
struct {
	__uint(type, BPF_MAP_TYPE_PERCPU_ARRAY);
	__type(key, u32);
	__type(value, struct guard_state);
	__uint(max_entries, 1);
} guard SEC(".maps");

/* Bounded borrowing (-b). A build task may run on an idle reserved CPU, only
 * while no foreground task is queued, and with a short slice. Foreground
 * reclaims the CPU at wakeup: ops.enqueue() preempts a borrowed reserved CPU
 * with an IPI (SCX_KICK_PREEMPT), so reclaim never waits for the tick, which
 * runs late on the test VM. cpu_ctx.borrowed says whether a reserved CPU is
 * currently running a borrowed build; it is set in ops.running() and cleared
 * in ops.stopping(), with atomics so that a foreground enqueue and a borrowed
 * switch-in cannot both miss each other (see track_borrow()).
 */
#define BORROW_SLICE (5ULL * 1000 * 1000)	/* 5 ms */
struct cpu_ctx {
	u64 borrowed;
};
struct {
	__uint(type, BPF_MAP_TYPE_PERCPU_ARRAY);
	__type(key, u32);
	__type(value, struct cpu_ctx);
	__uint(max_entries, 1);
} cpu_ctxs SEC(".maps");

struct {
	__uint(type, BPF_MAP_TYPE_PERCPU_ARRAY);
	__uint(key_size, sizeof(u32));
	__uint(value_size, sizeof(u64));
	__uint(max_entries, SIMPLE_NR_STATS);
} stats SEC(".maps");

static void stat_inc(u32 idx)
{
	u64 *cnt_p = bpf_map_lookup_elem(&stats, &idx);
	if (cnt_p)
		(*cnt_p)++;
}

/* Count an event on another CPU's slot. */
static void stat_inc_cpu(u32 idx, s32 cpu)
{
	u64 *cnt_p = bpf_map_lookup_percpu_elem(&stats, &idx, cpu);
	if (cnt_p)
		__sync_fetch_and_add(cnt_p, 1);
}

/* Exact cgroup v2 membership, including when the CPU controller is disabled. */
static __always_inline enum simple_class task_class(struct task_struct *p)
{
	enum simple_class cls = CLASS_UNRELATED;
	u64 id;

	if (foreground_id || build_id) {
		id = BPF_CORE_READ(p, cgroups, dfl_cgrp, kn, id);
		if (id && id == foreground_id)
			cls = CLASS_FOREGROUND;
		else if (id && id == build_id)
			cls = CLASS_BUILD;
	}
	return cls;
}

/* A build with no online non-reserved CPU in its affinity uses SHARED_DSQ.
 * The kernel checks the task's affinity when a CPU pulls from any of the DSQs.
 */
static __always_inline const struct cpumask *task_domain(struct task_struct *p, u64 *dsq)
{
	enum simple_class cls = task_class(p);
	const struct cpumask *domain;

	if (cls == CLASS_FOREGROUND) {
		domain = cast_mask(reserved_cpus);
		if (domain && bpf_cpumask_intersects(domain, p->cpus_ptr)) {
			*dsq = FOREGROUND_DSQ;
			return domain;
		}
	} else if (cls == CLASS_BUILD) {
		domain = cast_mask(build_cpus);
		if (domain && bpf_cpumask_intersects(domain, p->cpus_ptr)) {
			*dsq = BUILD_DSQ;
			return domain;
		}
	}
	return p->cpus_ptr;
}

static __always_inline bool is_reserved_cpu(s32 cpu)
{
	return (u32)cpu < 64 && (reserved_bits & (1ULL << cpu));
}

/* A direct insertion skips dispatch(). Preserve its order if work is queued. */
static __always_inline bool idle_local_ok(s32 cpu)
{
	u64 preferred = is_reserved_cpu(cpu) ? FOREGROUND_DSQ : BUILD_DSQ;

	return !scx_bpf_dsq_nr_queued(preferred) && !scx_bpf_dsq_nr_queued(SHARED_DSQ);
}

static __always_inline void insert_local(struct task_struct *p, u64 flags)
{
	stat_inc(STAT_LOCAL);
	scx_bpf_dsq_insert(p, SCX_DSQ_LOCAL, SCX_SLICE_DFL, flags);
}

/* Borrowing is allowed only while no foreground task is waiting anywhere. */
static __always_inline bool may_borrow(void)
{
	return borrow && reserved_bits && !scx_bpf_dsq_nr_queued(FOREGROUND_DSQ);
}

/* Full-barrier read, paired with the atomic set in track_borrow(). */
static __always_inline bool cpu_borrowed(s32 cpu)
{
	u32 zero = 0;
	struct cpu_ctx *cctx = bpf_map_lookup_percpu_elem(&cpu_ctxs, &zero, cpu);

	return cctx && __sync_fetch_and_or(&cctx->borrowed, 0);
}

/* A build was queued in BUILD_DSQ: wake one idle reserved CPU it may use. */
static __always_inline void kick_idle_reserved(struct task_struct *p)
{
	s32 c;

	bpf_for(c, 0, 64) {
		if (!(reserved_bits & (1ULL << c)) || !bpf_cpumask_test_cpu(c, p->cpus_ptr))
			continue;
		if (scx_bpf_test_and_clear_cpu_idle(c)) {
			stat_inc_cpu(STAT_BORROW_KICK, c);
			scx_bpf_kick_cpu(c, SCX_KICK_IDLE);
			return;
		}
	}
}

/* A foreground task was queued for @cpu (reserved and allowed for @p). If no
 * allowed reserved CPU is about to pick it up, preempt one running a borrowed
 * build. That CPU's next dispatch serves FOREGROUND_DSQ before anything else.
 */
static __always_inline void reclaim_borrowed(struct task_struct *p, s32 cpu)
{
	s32 c, target = -1;

	if (cpu_borrowed(cpu)) {
		target = cpu;
	} else if (scx_bpf_test_and_clear_cpu_idle(cpu)) {
		return;		/* idle: the SCX_KICK_IDLE below wakes it */
	} else {
		bpf_for(c, 0, 64) {
			if (!(reserved_bits & (1ULL << c)) || c == cpu ||
			    !bpf_cpumask_test_cpu(c, p->cpus_ptr))
				continue;
			if (cpu_borrowed(c)) {
				target = c;
				break;
			}
		}
	}
	if (target < 0)
		return;
	stat_inc_cpu(STAT_RECLAIM, target);
	scx_bpf_kick_cpu(target, SCX_KICK_PREEMPT);
}

s32 BPF_STRUCT_OPS(simple_select_cpu, struct task_struct *p, s32 prev_cpu, u64 wake_flags)
{
	const struct cpumask *domain = NULL;
	u64 dsq = SHARED_DSQ;
	bool idle = false;
	s32 cpu;

	if (reserved_bits)
		domain = task_domain(p, &dsq);
	if (dsq == SHARED_DSQ) {
		/* Includes unrelated tasks and the build affinity exception. */
		cpu = scx_bpf_select_cpu_dfl(p, prev_cpu, wake_flags, &idle);
	} else {
		cpu = scx_bpf_select_cpu_and(p, prev_cpu, wake_flags, domain, 0);
		idle = cpu >= 0;
		if (!idle && dsq == BUILD_DSQ && may_borrow()) {
			const struct cpumask *reserved = cast_mask(reserved_cpus);

			/* Non-reserved CPUs are busy: borrow an idle reserved one. */
			if (reserved) {
				cpu = scx_bpf_select_cpu_and(p, prev_cpu, wake_flags,
							     reserved, 0);
				if (cpu >= 0) {
					stat_inc_cpu(STAT_BORROW_WAKE, cpu);
					scx_bpf_dsq_insert(p, SCX_DSQ_LOCAL, BORROW_SLICE, 0);
					return cpu;
				}
			}
		}
		if (!idle) {
			if (bpf_cpumask_test_cpu(prev_cpu, domain) &&
			    bpf_cpumask_test_cpu(prev_cpu, p->cpus_ptr))
				return prev_cpu;
			return bpf_cpumask_any_and_distribute(domain, p->cpus_ptr);
		}
	}
	if (idle && (!reserved_bits || idle_local_ok(cpu)))
		insert_local(p, 0);
	return cpu;
}

void BPF_STRUCT_OPS(simple_enqueue, struct task_struct *p, u64 enq_flags)
{
	s32 cpu = scx_bpf_task_cpu(p);
	u64 dsq = SHARED_DSQ;

	if (reserved_bits) {
		const struct cpumask *domain = task_domain(p, &dsq);

		/* Use the wakeup rq. Requeues (including affinity/cgroup
		 * changes) can arrive on an rq outside the new domain.
		 */
		if (!bpf_cpumask_test_cpu(cpu, domain) ||
		    !bpf_cpumask_test_cpu(cpu, p->cpus_ptr)) {
			cpu = bpf_cpumask_any_and_distribute(domain, p->cpus_ptr);
		} else if (!__COMPAT_is_enq_cpu_selected(enq_flags) &&
			   idle_local_ok(cpu) && scx_bpf_test_and_clear_cpu_idle(cpu)) {
			/* A pinned wakeup may never pass through select_cpu(). */
			insert_local(p, enq_flags);
			return;
		}
	}
	if (reserved_bits && dsq == SHARED_DSQ && p->nr_cpus_allowed == 1 &&
	    is_reserved_cpu(cpu)) {
		u32 zero = 0;
		struct guard_state *gs = bpf_map_lookup_percpu_elem(&guard, &zero, cpu);
		u64 now = bpf_ktime_get_ns();

		scx_bpf_dsq_insert(p, SCX_DSQ_LOCAL_ON | cpu, SCX_SLICE_DFL, enq_flags);
		if (gs && now - gs->last_pinned >= PINNED_GAP) {
			gs->last_pinned = now;
			stat_inc(STAT_PINNED_PREEMPT);
			scx_bpf_kick_cpu(cpu, SCX_KICK_PREEMPT);
		} else {
			stat_inc(STAT_PINNED_LOCAL);
		}
		return;
	}
	stat_inc(STAT_GLOBAL);	/* count global queueing */

	if (fifo_sched) {
		scx_bpf_dsq_insert(p, dsq, SCX_SLICE_DFL, enq_flags);
	} else {
		u64 vtime = p->scx.dsq_vtime;

		/*
		 * Limit the amount of budget that an idling task can accumulate
		 * to one slice.
		 */
		if (time_before(vtime, vtime_now - SCX_SLICE_DFL))
			vtime = vtime_now - SCX_SLICE_DFL;

		scx_bpf_dsq_insert_vtime(p, dsq, SCX_SLICE_DFL, vtime,
					 enq_flags);
	}
	/* Borrow only if the build CPU chosen above is busy. If it is idle, the
	 * SCX_KICK_IDLE below wakes it instead.
	 */
	if (dsq == BUILD_DSQ && may_borrow() && !scx_bpf_test_and_clear_cpu_idle(cpu))
		kick_idle_reserved(p);
	else if (dsq == FOREGROUND_DSQ && borrow)
		reclaim_borrowed(p, cpu);
	/* A custom DSQ does not wake its consumers. Notify the very CPU
	 * eligible to pull this task. This must happen in every mode, not just
	 * with a reservation: with reservation off, a task pinned to an idle CPU
	 * (e.g. the CPU 3 worker) never passes through select_cpu(), so nothing
	 * else tells that CPU its SHARED_DSQ has work. In v7.0 the generic
	 * wakeup_preempt() path only reschedules when the task's class is above
	 * rq->next_class, so a wakeup can be missed while the CPU is on its way
	 * to idle. SCX_KICK_IDLE is cheap, never cuts a running slice and the
	 * kernel guarantees a busy CPU does a full dispatch cycle before idling.
	 * ENQ_LAST uses a plain kick since the CPU is about to switch away.
	 * The current task requeued locally during a switch needs no IPI.
	 */
	if ((enq_flags & SCX_ENQ_LAST) ||
	    cpu != bpf_get_smp_processor_id() || p != bpf_get_current_task_btf())
		scx_bpf_kick_cpu(cpu, (enq_flags & SCX_ENQ_LAST) ? 0 : SCX_KICK_IDLE);
}

void BPF_STRUCT_OPS(simple_dispatch, s32 cpu, struct task_struct *prev)
{
	bool reserved = is_reserved_cpu(cpu);
	u32 limit = reserved ? FOREGROUND_BURST : 1;
	u64 preferred = reserved ? FOREGROUND_DSQ : BUILD_DSQ;
	u32 zero = 0, *runs;
	struct guard_state *gs;
	u64 now;

	if (!reserved_bits) {
		scx_bpf_dsq_move_to_local(SHARED_DSQ);
		return;
	}

	stat_inc(STAT_DISP_CALLS);
	runs = bpf_map_lookup_elem(&preferred_runs, &zero);
	gs = bpf_map_lookup_elem(&guard, &zero);
	now = bpf_ktime_get_ns();
	if (gs && gs->force_shared) {
		gs->force_shared = false;
		/* Whether or not anything here can run on this CPU, restart the
		 * bound so the guard fires at most once per SHARED_WAIT_MAX.
		 */
		gs->last_shared = now;
		if (scx_bpf_dsq_move_to_local(SHARED_DSQ)) {
			if (runs)
				*runs = 0;
			stat_inc(STAT_DISP_GUARD);
			return;
		}
	}
	if (runs && *runs >= limit && scx_bpf_dsq_move_to_local(SHARED_DSQ)) {
		*runs = 0;
		if (gs)
			gs->last_shared = now;
		stat_inc(STAT_DISP_TURN);
		return;
	}
	if (scx_bpf_dsq_move_to_local(preferred)) {
		if (runs && *runs < limit)
			(*runs)++;
		stat_inc(STAT_DISP_PREFERRED);
		return;
	}
	if (scx_bpf_dsq_move_to_local(SHARED_DSQ)) {
		if (runs)
			*runs = 0;
		if (gs)
			gs->last_shared = now;
		stat_inc(STAT_DISP_SHARED);
		return;
	}
	/* Nothing shared could run here: nothing is waiting on this CPU. */
	if (gs)
		gs->last_shared = now;
	if (reserved && may_borrow() && scx_bpf_dsq_move_to_local(BUILD_DSQ)) {
		/* Foreground is not waiting, so restart its burst count. */
		if (runs)
			*runs = 0;
		stat_inc(STAT_BORROW_DISP);
		return;
	}
	if (!reserved && scx_bpf_dsq_move_to_local(FOREGROUND_DSQ)) {
		stat_inc(STAT_DISP_FG_BORROW);
		return;
	}
	stat_inc(STAT_DISP_NONE);

	/* ENQ_LAST lets an ineligible build leave a reserved CPU after an
	 * affinity change. Keep a legal last task running without an idle
	 * transition and a kick to get the very same task back.
	 */
	if (prev && (prev->scx.flags & SCX_TASK_QUEUED) &&
	    bpf_cpumask_test_cpu(cpu, prev->cpus_ptr)) {
		u64 dsq = SHARED_DSQ;

		task_domain(prev, &dsq);
		if (!(reserved && dsq == BUILD_DSQ))
			scx_bpf_task_set_slice(prev, SCX_SLICE_DFL);
		else if (may_borrow())
			/* Nothing else can use this reserved CPU: keep borrowing. */
			scx_bpf_task_set_slice(prev, BORROW_SLICE);
	}
}

void BPF_STRUCT_OPS(simple_tick, struct task_struct *p)
{
	s32 cpu = bpf_get_smp_processor_id();
	struct guard_state *gs;
	u64 dsq = SHARED_DSQ;
	u32 zero = 0;
	u64 now;

	stat_inc(STAT_TICKS);
	if (!reserved_bits || !is_reserved_cpu(cpu) ||
	    !scx_bpf_dsq_nr_queued(SHARED_DSQ))
		return;
	gs = bpf_map_lookup_elem(&guard, &zero);
	if (!gs || gs->force_shared)
		return;
	/* Only foreground work is preferred over shared work on this CPU. */
	task_domain(p, &dsq);
	if (dsq != FOREGROUND_DSQ)
		return;
	now = bpf_ktime_get_ns();
	if (!gs->last_shared) {
		gs->last_shared = now;
		return;
	}
	if (now - gs->last_shared < SHARED_WAIT_MAX)
		return;
	gs->force_shared = true;
	stat_inc(STAT_GUARD_FIRE);
	/* The kernel reschedules after ops.tick() when the slice is zero. */
	scx_bpf_task_set_slice(p, 0);
}

static __always_inline void account_running(struct task_struct *p)
{
	enum simple_class cls = task_class(p);
	char comm[TASK_COMM_LEN];

	stat_inc(STAT_CLASS_BASE + cls);

	if (watch_comm[0] && !bpf_core_read(comm, sizeof(comm), &p->comm) &&
	    !bpf_strncmp(comm, sizeof(comm), (const char *)watch_comm)) {
		watched_pid[cls] = p->pid;
		if (cls == CLASS_BUILD) {
			u32 key = STAT_WATCHED_BUILD;
			/* Attribute the switch-in to the task's runqueue. */
			u64 *runs = bpf_map_lookup_percpu_elem(&stats, &key, scx_bpf_task_cpu(p));

			if (runs)
				__sync_fetch_and_add(runs, 1);
		}
	}
}

/* Called as @p starts running on this CPU. A build running on a reserved CPU
 * is borrowing it: publish that for reclaim_borrowed(), cap its slice, and if
 * a foreground task was queued meanwhile, preempt at once. The atomic set and
 * the queue check here, and the DSQ insertion and cpu_borrowed() in
 * ops.enqueue(), are each ordered, so at least one side sees the other.
 */
static __always_inline void track_borrow(struct task_struct *p)
{
	s32 cpu = bpf_get_smp_processor_id();
	struct cpu_ctx *cctx;
	u64 dsq = SHARED_DSQ;
	u32 zero = 0;

	if (!borrow || !is_reserved_cpu(cpu))
		return;
	task_domain(p, &dsq);
	if (dsq != BUILD_DSQ)
		return;
	cctx = bpf_map_lookup_elem(&cpu_ctxs, &zero);
	if (!cctx)
		return;
	__sync_fetch_and_or(&cctx->borrowed, 1);
	stat_inc(STAT_BORROW_RUNS);
	if (p->scx.slice > BORROW_SLICE)
		scx_bpf_task_set_slice(p, BORROW_SLICE);
	if (scx_bpf_dsq_nr_queued(FOREGROUND_DSQ)) {
		stat_inc(STAT_RECLAIM_SELF);
		scx_bpf_kick_cpu(cpu, SCX_KICK_PREEMPT);
	}
}

void BPF_STRUCT_OPS(simple_running, struct task_struct *p)
{
	account_running(p);
	track_borrow(p);

	if (fifo_sched)
		return;

	/*
	 * Global vtime always progresses forward as tasks start executing. The
	 * test and update can be performed concurrently from multiple CPUs and
	 * thus racy. Any error should be contained and temporary. Let's just
	 * live with it.
	 */
	if (time_before(vtime_now, p->scx.dsq_vtime))
		vtime_now = p->scx.dsq_vtime;
}

void BPF_STRUCT_OPS(simple_stopping, struct task_struct *p, bool runnable)
{
	if (borrow && is_reserved_cpu(bpf_get_smp_processor_id())) {
		u32 zero = 0;
		struct cpu_ctx *cctx = bpf_map_lookup_elem(&cpu_ctxs, &zero);

		if (cctx)
			__sync_fetch_and_and(&cctx->borrowed, 0);
	}
	if (fifo_sched)
		return;

	/*
	 * Scale the execution time by the inverse of the weight and charge.
	 *
	 * Note that the default yield implementation yields by setting
	 * @p->scx.slice to zero and the following would treat the yielding task
	 * as if it has consumed all its slice. If this penalizes yielding tasks
	 * too much, determine the execution time by taking explicit timestamps
	 * instead of depending on @p->scx.slice.
	 */
	u64 delta = scale_by_task_weight_inverse(p, SCX_SLICE_DFL - p->scx.slice);

	scx_bpf_task_set_dsq_vtime(p, p->scx.dsq_vtime + delta);
}

void BPF_STRUCT_OPS(simple_enable, struct task_struct *p)
{
	scx_bpf_task_set_dsq_vtime(p, vtime_now);
}

static __always_inline s32 init_domains(void)
{
	struct bpf_cpumask *reserved, *build;
	const struct cpumask *online;
	u64 seen = 0;
	s32 cpu;

	reserved = bpf_cpumask_create();
	if (!reserved)
		return -ENOMEM;
	build = bpf_cpumask_create();
	if (!build) {
		bpf_cpumask_release(reserved);
		return -ENOMEM;
	}
	online = scx_bpf_get_online_cpumask();
	bpf_cpumask_copy(build, online);
	bpf_for(cpu, 0, 64) {
		if ((reserved_bits & (1ULL << cpu)) && bpf_cpumask_test_cpu(cpu, online)) {
			bpf_cpumask_set_cpu(cpu, reserved);
			bpf_cpumask_clear_cpu(cpu, build);
			seen |= 1ULL << cpu;
		}
	}
	scx_bpf_put_cpumask(online);
	if (seen != reserved_bits) {
		bpf_cpumask_release(build);
		bpf_cpumask_release(reserved);
		scx_bpf_error("reservation includes offline CPUs");
		return -EINVAL;
	}
	reserved = bpf_kptr_xchg(&reserved_cpus, reserved);
	if (reserved)
		bpf_cpumask_release(reserved);
	build = bpf_kptr_xchg(&build_cpus, build);
	if (build)
		bpf_cpumask_release(build);

	return 0;
}

s32 BPF_STRUCT_OPS_SLEEPABLE(simple_init)
{
	int ret;

	ret = scx_bpf_create_dsq(SHARED_DSQ, -1);
	if (ret) {
		scx_bpf_error("failed to create DSQ %d (%d)", SHARED_DSQ, ret);
		return ret;
	}

	if (reserved_bits) {
		ret = init_domains();
		if (ret)
			return ret;
		ret = scx_bpf_create_dsq(FOREGROUND_DSQ, -1);
		if (ret)
			return ret;
		ret = scx_bpf_create_dsq(BUILD_DSQ, -1);
		if (ret)
			return ret;
	}

	/* OS project: verify execution of our initialization callback. */
	bpf_printk("OS_PROJECT: Aaryaman Jhatakia - build_latency init OK");

	return 0;
}

void BPF_STRUCT_OPS(simple_exit, struct scx_exit_info *ei)
{
	UEI_RECORD(uei, ei);
}

SCX_OPS_DEFINE(simple_ops,
	       .select_cpu		= (void *)simple_select_cpu,
	       .enqueue			= (void *)simple_enqueue,
	       .dispatch		= (void *)simple_dispatch,
	       .tick			= (void *)simple_tick,
	       .running			= (void *)simple_running,
	       .stopping		= (void *)simple_stopping,
	       .enable			= (void *)simple_enable,
	       .init			= (void *)simple_init,
	       .exit			= (void *)simple_exit,
	       .name			= "build_latency");
