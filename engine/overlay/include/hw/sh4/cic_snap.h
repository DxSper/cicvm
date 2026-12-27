/* IDEmu CIC: full in-memory machine snapshot (see hw/sh4/cic_snap.c).
 * SPDX-License-Identifier: GPL-2.0-or-later
 */
#ifndef HW_SH4_CIC_SNAP_H
#define HW_SH4_CIC_SNAP_H
#include "qemu/timer.h"

typedef struct CicSnapIO CicSnapIO;
struct ptimer_state;

/* Each device describes its state once; the same function saves and loads. */
typedef void CicSnapFn(CicSnapIO *io, void *opaque);
void cic_snap_register(CicSnapFn *fn, void *opaque);

bool cic_snap_loading(CicSnapIO *io);
void cic_snap_buf(CicSnapIO *io, void *p, size_t n);
void cic_snap_sparse(CicSnapIO *io, void *p, size_t n);       /* mostly zero, multiple of 4 KiB */
void cic_snap_timer(CicSnapIO *io, QEMUTimer *t);
void cic_snap_ptimer(CicSnapIO *io, struct ptimer_state *t);
#define CIC_SNAP(io, lvalue) cic_snap_buf(io, &(lvalue), sizeof(lvalue))

#endif
