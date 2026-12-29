/*
 * CIC machine snapshots for the test bench (host side only, the firmware is untouched).
 *
 * QEMU's own savevm/migration cannot be used as is: the SH4 CPU, its INTC and TMU and the CIC boards have
 * no migration state. Here each of them registers one function describing its state (cic_snap_register), the
 * devices that do have one (PCI, OHCI, USB, virtual clock) go through qemu_save_device_state, and guest RAM
 * is handled as pages.
 *
 * Restoring in the same process copies only the pages the guest wrote since, and drops only the translated
 * code of these pages: the JIT cache stays warm. A snapshot can also be written to a file and read by
 * another process started with the same command line, which replaces the boot.
 *
 * HMP:  cic_snap save | load | verify | write <file> | read <file> | info
 * SPDX-License-Identifier: GPL-2.0-or-later
 */
#include "qemu/osdep.h"
#include "qemu/cutils.h"
#include "qemu/error-report.h"
#include "qemu/timer.h"
#include "qapi/error.h"
#include "qobject/qdict.h"
#include "monitor/hmp.h"
#include "monitor/monitor.h"
#include "io/channel-buffer.h"
#include "migration/global_state.h"
#include "migration/register.h"
#include "migration/vmstate.h"
#include "../migration/qemu-file.h"
#include "../migration/savevm.h"
#include "system/runstate.h"
#include "system/system.h"
#include "system/cpu-timers.h"
#include "system/memory.h"
#include "system/ramblock.h"
#include "system/ramlist.h"
#include "system/physmem.h"
#include "hw/core/cpu.h"
#include "hw/core/ptimer.h"
#include "exec/cputlb.h"
#include "exec/icount.h"
#include "exec/translation-block.h"
#include "exec/tb-flush.h"
#include "exec/target_page.h"
#include "hw/sh4/cic_snap.h"

#define PG 4096u
#define CHUNK_PAGES 256u
#define MAGIC "CICSNAP2"

/* ---- device state ---- */
struct CicSnapIO { QEMUFile *f; bool load; };
static struct { CicSnapFn *fn; void *opaque; } fns[32];
static int nfns;
static bool state_error;

bool cic_snap_loading(CicSnapIO *io) { return io->load; }

void cic_snap_buf(CicSnapIO *io, void *p, size_t n)
{
    if (io->load) {
        if (qemu_get_buffer(io->f, p, n) != n) {
            state_error = true;
        }
    } else {
        qemu_put_buffer(io->f, p, n);
    }
}

void cic_snap_sparse(CicSnapIO *io, void *p, size_t n)
{
    uint8_t *b = p;
    for (size_t o = 0; o < n; o += PG) {
        uint8_t used = !io->load && !buffer_is_zero(b + o, PG);
        cic_snap_buf(io, &used, 1);
        if (used) {
            cic_snap_buf(io, b + o, PG);
        } else if (io->load && !buffer_is_zero(b + o, PG)) {
            memset(b + o, 0, PG);
        }
    }
}

void cic_snap_timer(CicSnapIO *io, QEMUTimer *t)
{
    int64_t e = io->load ? 0 : (int64_t)timer_expire_time_ns(t);
    CIC_SNAP(io, e);
    if (io->load) {
        if (e < 0) {
            timer_del(t);
        } else {
            timer_mod_ns(t, e);
        }
    }
}

void cic_snap_ptimer(CicSnapIO *io, struct ptimer_state *t)
{
    Error *err = NULL;
    if (io->load ? vmstate_load_state(io->f, &vmstate_ptimer, t, vmstate_ptimer.version_id, &err)
                 : vmstate_save_state(io->f, &vmstate_ptimer, t, NULL, &err)) {
        error_report_err(err);
        state_error = true;
    }
}

static void snap_save_state(QEMUFile *f, void *opaque)
{
    CicSnapIO io = { f, false };
    for (int i = 0; i < nfns; i++) {
        uint32_t tag = 0xC1C00000u | i;
        CIC_SNAP(&io, tag);
        fns[i].fn(&io, fns[i].opaque);
    }
}

static int snap_load_state(QEMUFile *f, void *opaque, int version_id)
{
    CicSnapIO io = { f, true };
    for (int i = 0; i < nfns; i++) {
        uint32_t tag = 0;
        CIC_SNAP(&io, tag);
        if (tag != (0xC1C00000u | i)) {
            error_report("cic_snap: device %d out of step (%08x)", i, tag);
            return -EINVAL;
        }
        fns[i].fn(&io, fns[i].opaque);
    }
    return state_error ? -EINVAL : 0;
}

/*
 * Timers are saved with the time they expire at.  The clock of the VM that boots
 * counts instructions and that of the one that resumes follows the host: without
 * this, the timers would be due as much too late as the first one was ahead.
 */
static int64_t saved_clock;

static void snap_clock(CicSnapIO *io, void *opaque)
{
    saved_clock = qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL);
    CIC_SNAP(io, saved_clock);
}

static const SaveVMHandlers snap_ops = { .save_state = snap_save_state, .load_state = snap_load_state };

void cic_snap_register(CicSnapFn *fn, void *opaque)
{
    if (!nfns) {
        register_savevm_live("cic-snap", 0, 1, &snap_ops, NULL);
        fns[nfns++].fn = snap_clock;
    }
    assert(nfns < ARRAY_SIZE(fns));
    fns[nfns].fn = fn;
    fns[nfns++].opaque = opaque;
}

/* ---- RAM ---- */
typedef struct SnapBlock {
    RAMBlock *rb;
    char id[64];
    uint8_t *host;
    ram_addr_t start;
    uint32_t pages;
    uint32_t *slot;             /* 0 = zero page, otherwise index + 1 in the pool */
} SnapBlock;

static SnapBlock blocks[16];
static int nblocks;
static GPtrArray *pool;         /* chunks of CHUNK_PAGES pages */
static GMappedFile *pool_file;  /* after a read, the pages stay in the file: one copy for all the VMs using it */
static const uint8_t *pool_map;
static uint32_t pool_used;
static uint8_t *dev_state;
static size_t dev_len;
static bool have_snap, logging;
static const uint8_t zero_page[PG];

static const uint8_t *pool_page(uint32_t n)
{
    if (pool_map) {
        return pool_map + (size_t)n * PG;
    }
    return (uint8_t *)g_ptr_array_index(pool, n / CHUNK_PAGES) + (n % CHUNK_PAGES) * PG;
}

static uint8_t *pool_new(uint32_t *slot)
{
    if (pool_used / CHUNK_PAGES >= pool->len) {
        g_ptr_array_add(pool, g_malloc(CHUNK_PAGES * PG));
    }
    *slot = ++pool_used;
    return (uint8_t *)pool_page(pool_used - 1);
}

static const uint8_t *saved_page(SnapBlock *b, uint32_t p)
{
    return b->slot[p] ? pool_page(b->slot[p] - 1) : zero_page;
}

static int add_block(RAMBlock *rb, void *opaque)
{
    SnapBlock *b;
    if (!qemu_ram_is_migratable(rb) || !qemu_ram_get_used_length(rb)) {
        return 0;
    }
    assert(nblocks < ARRAY_SIZE(blocks));
    b = &blocks[nblocks++];
    b->rb = rb;
    pstrcpy(b->id, sizeof(b->id), qemu_ram_get_idstr(rb));
    b->host = qemu_ram_get_host_addr(rb);
    b->start = qemu_ram_get_offset(rb);
    b->pages = qemu_ram_get_used_length(rb) / PG;
    b->slot = g_new0(uint32_t, b->pages);
    return 0;
}

static void ram_forget(void)
{
    if (!pool) {
        pool = g_ptr_array_new_with_free_func(g_free);
    }
    if (!nblocks) {
        qemu_ram_foreach_block(add_block, NULL);
    }
    for (int i = 0; i < nblocks; i++) {
        memset(blocks[i].slot, 0, blocks[i].pages * sizeof(uint32_t));
    }
    pool_used = 0;
    if (pool_file) {
        g_mapped_file_unref(pool_file);
        pool_file = NULL;
        pool_map = NULL;
    }
}

/*
 * After a read: make every zero page of the snapshot really zero, without occupying host memory for it.
 * (The JIT cache was dropped by RUN_STATE_RESTORE_VM.)
 */
static void ram_scrub(void)
{
    for (int i = 0; i < nblocks; i++) {
        SnapBlock *b = &blocks[i];
        for (uint32_t p = 0, e; p < b->pages; p = e) {
            for (e = p + 1; !b->slot[p] && e < b->pages && !b->slot[e]; e++) {
            }
            if (!b->slot[p]) {
                uint8_t *h = b->host + (size_t)p * PG;
                size_t n = (size_t)(e - p) * PG;
#ifdef _WIN32
                if (VirtualFree(h, n, MEM_DECOMMIT) && VirtualAlloc(h, n, MEM_COMMIT, PAGE_READWRITE)) {
                    continue;
                }
                error_report("cic_snap: cannot reset memory");
                abort();
#else
                memset(h, 0, n);
#endif
            }
        }
    }
}

static void ram_track(void)
{
    if (!logging) {
        logging = memory_global_dirty_log_start(GLOBAL_DIRTY_MIGRATION, NULL);
    }
    for (int i = 0; i < nblocks; i++) {
        physical_memory_test_and_clear_dirty(blocks[i].start, (ram_addr_t)blocks[i].pages * PG,
                                             DIRTY_MEMORY_MIGRATION, NULL);
    }
}

static void put_page(SnapBlock *b, uint32_t p)
{
    ram_addr_t a = b->start + (ram_addr_t)p * PG;
    memcpy(b->host + (size_t)p * PG, saved_page(b, p), PG);
    tb_invalidate_phys_range(NULL, a, a + PG - 1);
    physical_memory_set_dirty_range(a, PG, 1 << DIRTY_MEMORY_VGA);
}

/*
 * DIRTY = pages written since the snapshot, SCRUBBED = everything but the zero pages (just after ram_scrub),
 * ALL = compare everything, whatever the dirty log says. Returns the number of pages put back.
 */
typedef enum { DIRTY, SCRUBBED, ALL } Scope;
static uint32_t ram_restore(Scope scope, uint32_t *seen)
{
    uint32_t n = 0;
    *seen = 0;
    for (int i = 0; i < nblocks; i++) {
        SnapBlock *b = &blocks[i];
        for (uint32_t p = 0; p < b->pages; p++) {
            if (scope == SCRUBBED && !b->slot[p]) {
                continue;
            }
            if (scope == DIRTY && logging &&
                !physical_memory_get_dirty_flag(b->start + (ram_addr_t)p * PG, DIRTY_MEMORY_MIGRATION)) {
                continue;
            }
            (*seen)++;
            if (memcmp(b->host + (size_t)p * PG, saved_page(b, p), PG)) {
                put_page(b, p);
                n++;
            }
        }
    }
    return n;
}

/* ---- whole machine ---- */
static bool devices_save(Error **errp)
{
    QIOChannelBuffer *ch = qio_channel_buffer_new(8 * 1024 * 1024);
    QEMUFile *f = qemu_file_new_output(QIO_CHANNEL(ch));
    int r;
    state_error = false;
    r = qemu_save_device_state(f, errp);
    qemu_fflush(f);
    if (r == 0 && state_error) {
        r = -EINVAL;
    }
    if (r == 0) {
        g_free(dev_state);
        dev_len = ch->usage;
        dev_state = g_memdup2(ch->data, dev_len);
    }
    qemu_fclose(f);
    object_unref(OBJECT(ch));
    return r == 0;
}

static bool devices_load(Error **errp)
{
    QIOChannelBuffer *ch = qio_channel_buffer_new(dev_len);
    QEMUFile *f;
    int r;
    memcpy(ch->data, dev_state, dev_len);
    ch->usage = dev_len;
    f = qemu_file_new_input(QIO_CHANNEL(ch));
    state_error = false;
    r = qemu_load_device_state(f, errp);
    qemu_fclose(f);
    object_unref(OBJECT(ch));
    return r == 0 && !state_error;
}

static bool snap_save(Error **errp)
{
    if (!devices_save(errp)) {
        return false;
    }
    ram_forget();
    for (int i = 0; i < nblocks; i++) {
        SnapBlock *b = &blocks[i];
        for (uint32_t p = 0; p < b->pages; p++) {
            const uint8_t *src = b->host + (size_t)p * PG;
            if (!buffer_is_zero(src, PG)) {
                memcpy(pool_new(&b->slot[p]), src, PG);
            }
        }
    }
    g_ptr_array_set_size(pool, DIV_ROUND_UP(pool_used, CHUNK_PAGES));
    ram_track();
    have_snap = true;
    return true;
}

static bool snap_load(Scope scope, uint32_t *copied, uint32_t *seen, Error **errp)
{
    *copied = ram_restore(scope, seen);
    if (!devices_load(errp)) {
        return false;
    }
    if (!icount_enabled()) {
        cpu_set_clock(saved_clock);
    }
    ram_track();
    tlb_flush(first_cpu);
    return true;
}

/* ---- files ---- */
static bool file_write(const char *path, Error **errp)
{
    FILE *f = fopen(path, "wb");
    uint64_t len = dev_len;
    uint32_t n = nblocks;
    bool ok;
    if (!f) {
        error_setg_errno(errp, errno, "cannot create %s", path);
        return false;
    }
    setvbuf(f, NULL, _IOFBF, 1 << 20);
    fwrite(MAGIC, 8, 1, f);
    fwrite(&len, sizeof(len), 1, f);
    fwrite(dev_state, 1, dev_len, f);
    fwrite(&n, sizeof(n), 1, f);
    for (int i = 0; i < nblocks; i++) {
        fwrite(blocks[i].id, sizeof(blocks[i].id), 1, f);
        fwrite(&blocks[i].pages, sizeof(uint32_t), 1, f);
        fwrite(blocks[i].slot, sizeof(uint32_t), blocks[i].pages, f);
    }
    fwrite(&pool_used, sizeof(pool_used), 1, f);
    for (uint32_t p = 0; p < pool_used; p += CHUNK_PAGES) {
        fwrite(pool_page(p), PG, MIN(CHUNK_PAGES, pool_used - p), f);
    }
    ok = !ferror(f);
    if (fclose(f) || !ok) {
        error_setg(errp, "write error on %s", path);
        return false;
    }
    return true;
}

static bool file_read(const char *path, Error **errp)
{
    FILE *f = fopen(path, "rb");
    char magic[8], id[64];
    uint64_t len;
    uint32_t n, pages, used;
    long pos;
    bool ok = false;
    if (!f) {
        error_setg_errno(errp, errno, "cannot open %s", path);
        return false;
    }
    setvbuf(f, NULL, _IOFBF, 1 << 20);
    if (fread(magic, 8, 1, f) != 1 || memcmp(magic, MAGIC, 8) || fread(&len, sizeof(len), 1, f) != 1 ||
        len > 256 * 1024 * 1024) {
        goto out;
    }
    have_snap = false;
    ram_forget();
    g_free(dev_state);
    dev_len = len;
    dev_state = g_malloc(dev_len);
    if (fread(dev_state, 1, dev_len, f) != dev_len || fread(&n, sizeof(n), 1, f) != 1 || n != nblocks) {
        goto out;
    }
    for (int i = 0; i < nblocks; i++) {
        if (fread(id, sizeof(id), 1, f) != 1 || strncmp(id, blocks[i].id, sizeof(id)) ||
            fread(&pages, sizeof(pages), 1, f) != 1 || pages != blocks[i].pages ||
            fread(blocks[i].slot, sizeof(uint32_t), pages, f) != pages) {
            goto out;
        }
    }
    if (fread(&used, sizeof(used), 1, f) != 1) {
        goto out;
    }
    for (int i = 0; i < nblocks; i++) {
        for (uint32_t p = 0; p < blocks[i].pages; p++) {
            if (blocks[i].slot[p] > used) {
                goto out;
            }
        }
    }
    pos = ftell(f);
    pool_file = g_mapped_file_new(path, FALSE, NULL);
    if (!pool_file || g_mapped_file_get_length(pool_file) != (size_t)pos + (size_t)used * PG) {
        goto out;
    }
    pool_map = (const uint8_t *)g_mapped_file_get_contents(pool_file) + pos;
    pool_used = used;
    g_ptr_array_set_size(pool, 0);
    ram_scrub();
    ok = have_snap = true;
out:
    if (!ok) {
        error_setg(errp, "%s does not match this machine or is damaged", path);
    }
    fclose(f);
    return ok;
}

void hmp_cic_snap(Monitor *mon, const QDict *qdict)
{
    const char *op = qdict_get_str(qdict, "op"), *arg = qdict_get_try_str(qdict, "arg");
    int64_t t0 = get_clock();
    uint32_t copied = 0, seen = 0;
    Error *err = NULL;
    bool ok = false, run = runstate_is_running();

    if (!nfns) {
        monitor_printf(mon, "cic_snap: ERROR not a cic machine\n");
        return;
    }
    if (!strcmp(op, "info")) {
        monitor_printf(mon, "cic_snap: %s, %u pages (%u MiB), devices %zu bytes\n", have_snap ? "present" : "none",
                       pool_used, pool_used / 256, dev_len);
        for (int i = 0; i < nblocks; i++) {
            monitor_printf(mon, "  %s: %u pages\n", blocks[i].id, blocks[i].pages);
        }
        return;
    }
    if (!strcmp(op, "save")) {
        vm_stop(RUN_STATE_SAVE_VM);
        global_state_store();       /* the restore refuses an empty one */
        ok = snap_save(&err);
    } else if (!strcmp(op, "load") || !strcmp(op, "verify")) {
        if (!have_snap) {
            error_setg(&err, "no snapshot");
        } else {
            /* not RESTORE_VM: that state drops the whole JIT cache, put_page() drops what changed */
            vm_stop(RUN_STATE_PAUSED);
            ok = snap_load(DIRTY, &copied, &seen, &err);
            if (ok && op[0] == 'v') {
                /* anything a full comparison still finds is a page the dirty log missed */
                uint32_t s, missed = ram_restore(ALL, &s);
                monitor_printf(mon, "cic_snap: verify missed=%u of %u pages\n", missed, s);
            }
        }
    } else if (!strcmp(op, "write") && arg) {
        if (!have_snap) {
            error_setg(&err, "no snapshot");
        } else {
            ok = file_write(arg, &err);
        }
    } else if (!strcmp(op, "read") && arg) {
        vm_stop(RUN_STATE_RESTORE_VM);
        run = true;
        ok = file_read(arg, &err) && snap_load(SCRUBBED, &copied, &seen, &err);
    } else {
        error_setg(&err, "usage: cic_snap save|load|verify|write <file>|read <file>|info");
    }
    if (run && (ok || !strcmp(op, "save"))) {
        vm_start();
    }
    if (ok) {
        monitor_printf(mon, "cic_snap: OK %s copied=%u seen=%u ms=%.1f\n", op, copied, seen,
                       (get_clock() - t0) / 1e6);
    } else {
        monitor_printf(mon, "cic_snap: ERROR %s\n", err ? error_get_pretty(err) : "device state");
        error_free(err);
    }
}
