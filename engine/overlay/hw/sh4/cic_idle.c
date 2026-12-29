/*
 * The CIC kernel has no sleep instruction in its idle thread: it loops on a
 * kernel call. Each pass may still complete deferred work, so the vCPU only
 * sleeps after a run of passes with no interrupt and no other call between them.
 * It never sleeps before the first interrupt: until the kernel has started its
 * clock, nothing would wake it.
 *
 * SPDX-License-Identifier: GPL-2.0-or-later
 */
#include "qemu/osdep.h"
#include "cpu.h"
#include "qemu/main-loop.h"
#include "qemu/timer.h"
#include "monitor/hmp.h"
#include "monitor/monitor.h"
#include "qobject/qdict.h"
#include "system/cpu-timers.h"
#include "hw/sh4/cic_idle.h"

#define IDLE_CALL_PC    0x8807422cu
#define IDLE_CALL       2
#define QUIET_PASSES    8

CicStats cic_stats;
static unsigned quiet_passes;
static bool interrupted;        /* since the reset */
static bool warp;

void cic_idle_busy(void)
{
    interrupted = true;
    quiet_passes = 0;
}

void cic_idle_reset(void)
{
    interrupted = false;
    quiet_passes = 0;
}

/* Move the virtual clock to the next timer and run it, as icount does. */
static void skip_to_next_timer(void)
{
    int64_t ns;

    BQL_LOCK_GUARD();
    ns = qemu_clock_deadline_ns_all(QEMU_CLOCK_VIRTUAL, QEMU_TIMER_ATTR_ALL);
    if (ns > 0) {
        cpu_skip_clock(ns);
        cic_stats.skipped_ns += ns;
    }
    if (ns >= 0) {
        qemu_clock_run_timers(QEMU_CLOCK_VIRTUAL);
    }
}

bool cic_idle_trap(CPUArchState *env, uint32_t tra)
{
    if (tra != IDLE_CALL) {
        quiet_passes = 0;
        return false;
    }
    if (env->pc != IDLE_CALL_PC || !(env->sr & (1u << SR_MD)) || (env->sr & (1u << SR_BL))) {
        quiet_passes = 0;
        return false;
    }
    if (!interrupted || ++quiet_passes < QUIET_PASSES) {
        return false;
    }
    quiet_passes = 0;
    if (qatomic_read(&warp)) {
        skip_to_next_timer();
        return false;
    }
    cic_stats.halts++;
    return true;
}

void hmp_cic_warp(Monitor *mon, const QDict *qdict)
{
    qatomic_set(&warp, qdict_get_bool(qdict, "on"));
    monitor_printf(mon, "cic_warp: OK %s\n", warp ? "on" : "off");
}

void hmp_cic_stats(Monitor *mon, const QDict *qdict)
{
    const SH4MMUStats *m = &sh4_mmu_stats;

    monitor_printf(mon, "halts=%" PRIu64 " skipped_ms=%" PRIu64
                   " ldtlb=%" PRIu64
                   " asid_switches=%" PRIu64 " asid_evictions=%" PRIu64
                   " fills=%" PRIu64 " shadow_hits=%" PRIu64 "\n",
                   cic_stats.halts, cic_stats.skipped_ns / SCALE_MS,
                   m->ldtlb, m->asid_switches,
                   m->asid_evictions, m->fills, m->shadow_hits);
}
