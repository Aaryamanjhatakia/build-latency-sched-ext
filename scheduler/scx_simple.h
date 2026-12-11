/* SPDX-License-Identifier: GPL-2.0 */
#ifndef __SCX_SIMPLE_H
#define __SCX_SIMPLE_H

enum simple_class {
	CLASS_FOREGROUND,
	CLASS_BUILD,
	CLASS_UNRELATED,
	SIMPLE_NR_CLASSES,
};

/* Preserve the original queue counter indices. */
enum simple_stat {
	STAT_LOCAL,
	STAT_GLOBAL,
	STAT_CLASS_BASE,
	STAT_WATCHED_BUILD = STAT_CLASS_BASE + SIMPLE_NR_CLASSES,
	/* Per-CPU dispatch diagnostics (reservation mode). */
	STAT_DISP_CALLS,	/* simple_dispatch() invocations */
	STAT_DISP_TURN,		/* SHARED_DSQ moved on the burst turn */
	STAT_DISP_PREFERRED,	/* preferred DSQ moved */
	STAT_DISP_SHARED,	/* SHARED_DSQ moved after preferred was empty */
	STAT_DISP_FG_BORROW,	/* non-reserved CPU moved FOREGROUND_DSQ */
	STAT_DISP_NONE,		/* nothing moved (prev may keep running) */
	STAT_GUARD_FIRE,	/* tick ended a foreground slice for waiting shared work */
	STAT_DISP_GUARD,	/* SHARED_DSQ moved because the guard fired */
	STAT_TICKS,		/* ops.tick() calls (measures the tick rate) */
	STAT_PINNED_PREEMPT,	/* task pinned to a reserved CPU sent straight there + preempt */
	STAT_PINNED_LOCAL,	/* same, within PINNED_GAP: local DSQ, no preempt */
	/* Borrowing (-b), all counted on the reserved CPU concerned. */
	STAT_BORROW_WAKE,	/* waking build placed directly on this idle reserved CPU */
	STAT_BORROW_KICK,	/* queued build: this idle reserved CPU was kicked */
	STAT_BORROW_DISP,	/* this reserved CPU's dispatch pulled BUILD_DSQ */
	STAT_BORROW_RUNS,	/* a borrowed build started running here */
	STAT_RECLAIM,		/* foreground wakeup preempted the borrowed build here */
	STAT_RECLAIM_SELF,	/* borrowed build started while foreground was queued */
	SIMPLE_NR_STATS,
};

#endif
