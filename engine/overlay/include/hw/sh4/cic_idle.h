/* CIC: idle detection, virtual clock jumps and engine counters. */
#ifndef HW_SH4_CIC_IDLE_H
#define HW_SH4_CIC_IDLE_H

typedef struct CicStats {
    uint64_t halts;         /* times the vCPU slept in the guest's idle loop */
    uint64_t skipped_ns;    /* virtual time skipped by cic_warp */
} CicStats;

extern CicStats cic_stats;

/* TRAPA hook. True: put the vCPU to sleep until the next interrupt. */
bool cic_idle_trap(CPUArchState *env, uint32_t tra);
/* The guest takes an interrupt. */
void cic_idle_busy(void);
void cic_idle_reset(void);

#endif
