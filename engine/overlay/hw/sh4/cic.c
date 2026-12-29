/*
 * IDEmu CIC: BMW CIC High (Harman "BMW L6"), minimal board for QNX 6.3 / SH7785.
 *
 * Base: hw/sh4/sh7750.c (CPU registers, memory-mapped TLB) + SH7785 on-chip peripherals.
 * Board hardware that QEMU lacks (FPGA, Carmine, V850...) is added as the original
 * firmware touches it.
 * SPDX-License-Identifier: GPL-2.0-or-later
 */
#include "qemu/osdep.h"
#include "qemu/log.h"
#include "qemu/units.h"
#include "qapi/error.h"
#include "hw/core/sysbus.h"
#include "hw/core/irq.h"
#include "hw/sh4/sh.h"
#include "hw/core/boards.h"
#include "hw/core/loader.h"
#include "hw/core/qdev-properties.h"
#include "hw/core/qdev-properties-system.h"
#include "hw/core/cpu.h"
#include "hw/misc/unimp.h"
#include "system/system.h"
#include "system/reset.h"
#include "target/sh4/cpu.h"
#include "exec/cputlb.h"
#include "hw/sh4/sh_intc.h"
#include "hw/timer/tmu012.h"
#include "hw/block/flash.h"
#include "system/blockdev.h"
#include "hw/core/qdev-properties.h"
#include "qemu/error-report.h"
#include "qemu/main-loop.h"
#include "qemu/thread.h"
#ifdef _WIN32
/* Native Windows: CIC_INPUT / CIC_OUTPUT are "127.0.0.1:port" addresses (loopback UDP); QEMU's osdep.h already includes winsock2 */
#include <ws2tcpip.h>
#else
#include <sys/socket.h>
#include <sys/un.h>
#endif
#include "cic.h"
#include "hw/sh4/cic_snap.h"
#include "hw/sh4/cic_idle.h"

#define RAM_BASE   0x08000000

#define MM_REGION_MASK   0x07000000
#define MM_ICACHE_ADDR   (0)
#define MM_ICACHE_DATA   (1)
#define MM_ITLB_ADDR     (2)
#define MM_ITLB_DATA     (3)
#define MM_OCACHE_ADDR   (4)
#define MM_OCACHE_DATA   (5)
#define MM_UTLB_ADDR     (6)
#define MM_UTLB_DATA     (7)
#define MM_REGION_TYPE(addr)  ((addr & MM_REGION_MASK) >> 24)

MemoryRegion *cic_oc;

void cic_map_dual(MemoryRegion *mr, hwaddr p4)
{
    MemoryRegion *a7 = g_new(MemoryRegion, 1);
    memory_region_add_subregion(cic_oc, p4, mr);
    memory_region_init_alias(a7, NULL, "a7", mr, 0, memory_region_size(mr));
    memory_region_add_subregion(cic_oc, p4 & 0x1fffffff, a7);
}

typedef struct CicState {
    SuperHCPU *cpu;
    MemoryRegion ccn, ccn_a7, mmct;
    uint32_t ccr, pascr, irmcr, qacr[2];
    uint8_t basr[2];
} CicState;

static CicState cic;

/* ------------------------------------------------------------------ CCN (0xFF000000) */
static uint64_t ccn_read(void *opaque, hwaddr a, unsigned size)
{
    CPUSH4State *env = &cic.cpu->env;
    SuperHCPUClass *scc = SUPERH_CPU_GET_CLASS(cic.cpu);
    switch (a) {
    case 0x00: return env->pteh;
    case 0x04: return env->ptel;
    case 0x08: return env->ttb;
    case 0x0c: return env->tea;
    case 0x10: return env->mmucr;
    case 0x14: return cic.basr[0];
    case 0x18: return cic.basr[1];
    case 0x1c: return cic.ccr;
    case 0x20: return env->tra;
    case 0x24: return env->expevt;
    case 0x28: return env->intevt;
    case 0x30: return scc->pvr;
    case 0x34: return env->ptea;
    case 0x38: return cic.qacr[0];
    case 0x3c: return cic.qacr[1];
    case 0x40: return scc->cvr;
    case 0x44: return scc->prr;
    case 0x70: return cic.pascr;
    case 0x78: return cic.irmcr;
    default:
        qemu_log_mask(LOG_UNIMP, "ccn: read  %02x (%u)\n", (unsigned)a, size);
        return 0;
    }
}

static void ccn_write(void *opaque, hwaddr a, uint64_t v, unsigned size)
{
    CPUSH4State *env = &cic.cpu->env;
    switch (a) {
    case 0x00:
        if ((env->pteh & 0xff) != (v & 0xff)) {
            cpu_sh4_set_asid(env, v & 0xff);
        }
        env->pteh = v; return;
    case 0x04: env->ptel = v; return;
    case 0x08: env->ttb = v; return;
    case 0x0c: env->tea = v; return;
    case 0x10:
        if (v & MMUCR_TI) {
            cpu_sh4_invalidate_tlb(env);
        } else if ((env->mmucr ^ v) & (MMUCR_AT | MMUCR_SV)) {
            tlb_flush(CPU(cic.cpu));   /* translation on/off or ASID rule changed */
        }
        env->mmucr = v & ~MMUCR_TI; return;
    case 0x14: cic.basr[0] = v; return;
    case 0x18: cic.basr[1] = v; return;
    case 0x1c: cic.ccr = v; return;
    case 0x20: env->tra = v & 0x7ff; return;
    case 0x24: env->expevt = v & 0x7ff; return;
    case 0x28: env->intevt = v & 0x7ff; return;
    case 0x34: env->ptea = v & 0xf; return;
    case 0x38: cic.qacr[0] = v; return;
    case 0x3c: cic.qacr[1] = v; return;
    case 0x70: cic.pascr = v; return;
    case 0x78: cic.irmcr = v; return;
    default:
        qemu_log_mask(LOG_UNIMP, "ccn: write %02x = %08x (%u)\n", (unsigned)a, (unsigned)v, size);
    }
}

static const MemoryRegionOps ccn_ops = {
    .read = ccn_read, .write = ccn_write,
    .valid.min_access_size = 1, .valid.max_access_size = 4,
    .endianness = DEVICE_NATIVE_ENDIAN,
};

/* ------------------------------------------------------------------ memory-mapped cache and TLB (0xF0000000) */
static uint64_t mmct_read(void *opaque, hwaddr addr, unsigned size)
{
    CPUSH4State *env = &cic.cpu->env;
    switch (MM_REGION_TYPE(addr)) {
    case MM_ITLB_ADDR: return cpu_sh4_read_mmaped_itlb_addr(env, addr);
    case MM_ITLB_DATA: return cpu_sh4_read_mmaped_itlb_data(env, addr);
    case MM_UTLB_ADDR: return cpu_sh4_read_mmaped_utlb_addr(env, addr);
    case MM_UTLB_DATA: return cpu_sh4_read_mmaped_utlb_data(env, addr);
    default: return 0;
    }
}

static void mmct_write(void *opaque, hwaddr addr, uint64_t v, unsigned size)
{
    CPUSH4State *env = &cic.cpu->env;
    switch (MM_REGION_TYPE(addr)) {
    case MM_ITLB_ADDR: cpu_sh4_write_mmaped_itlb_addr(env, addr, v); break;
    case MM_ITLB_DATA: cpu_sh4_write_mmaped_itlb_data(env, addr, v); break;
    case MM_UTLB_ADDR: cpu_sh4_write_mmaped_utlb_addr(env, addr, v); break;
    case MM_UTLB_DATA: cpu_sh4_write_mmaped_utlb_data(env, addr, v); break;
    default: break;
    }
}

static const MemoryRegionOps mmct_ops = {
    .read = mmct_read, .write = mmct_write,
    .endianness = DEVICE_NATIVE_ENDIAN,
};

/* ------------------------------------------------------------------ input (iDrive controller)
 * HmiMain receives the rotary knob and buttons as MTP telegrams (MOST messages of FBlock 0xE5) coming from the Root. The
 * HmiMain patch (tools/cic/hmiinput.py) adds a thread that requests telegrams from QEMU with "trapa #0xC3"
 * (r0 = 0x1DE30000 | op):
 *   op 0: classify the thread (r4 = this, r5 = buf): 2 = 1st call (create the injection thread), 0 = real thread,
 *         1 = injection thread
 *   op 1: next queued telegram: returns its size (0 = none) and makes it current
 *   op 2: 32-bit word (little-endian) of the current telegram at offset r4
 *   op 3/4/5: telegram sent by the HMI to FBlock 0xE5 (start with r4 = size; byte r5 at offset r4; end)
 * Telegrams arrive on the Unix datagram socket CIC_INPUT, one line per telegram: "t <hex>" (IDEmu builds them);
 * those the HMI sends to the controller go out as "x <hex>" to the socket CIC_OUTPUT (IDEmu's virtual controller replies).
 * "c <channel> <hex>" is a message on an IPC channel of the IOC, in both directions. Channel 3 carries the state of the
 * MOST network, and channel 4 its messages.
 * On Windows both are UDP on 127.0.0.1 (CIC_INPUT/CIC_OUTPUT = "127.0.0.1:port"); the byte protocol is the same.
 * CIC_INPUT_DEBUG=1 prints each telegram to stderr. */
#define TEL_MAX 512
#define TEL_Q 256
typedef struct Tel { uint16_t len; uint8_t d[TEL_MAX]; } Tel;
static Tel telq[TEL_Q], tel_cur;
static unsigned telq_r, telq_w;
static QemuMutex tel_lock;
static uint32_t hc_this, hc_buf;
static int in_fd = -1, out_fd = -1;
#ifdef _WIN32
static struct sockaddr_in out_addr;
static QemuThread in_thread;
/* "127.0.0.1:port" -> sockaddr_in (always loopback, whatever host is written) */
static bool cic_parse_addr(const char *s, struct sockaddr_in *sa)
{
    const char *colon = s ? strrchr(s, ':') : NULL;
    int port = colon ? atoi(colon + 1) : 0;
    if (port <= 0 || port > 65535) {
        return false;
    }
    memset(sa, 0, sizeof(*sa));
    sa->sin_family = AF_INET;
    sa->sin_port = htons((unsigned short)port);
    sa->sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    return true;
}
/* mingw-w64 does not guarantee strtok_r: same semantics (consecutive delimiters are skipped) */
static char *cic_strtok_r(char *s, const char *delim, char **save)
{
    char *p = s ? s : *save, *tok;
    if (!p) {
        return NULL;
    }
    p += strspn(p, delim);
    if (!*p) {
        *save = NULL;
        return NULL;
    }
    tok = p;
    p += strcspn(p, delim);
    if (*p) {
        *p++ = 0;
    }
    *save = p;
    return tok;
}
#else
static struct sockaddr_un out_addr;
#define cic_strtok_r strtok_r
#endif
static uint8_t tx_buf[TEL_MAX];
static unsigned tx_len;
static bool in_dbg;

static int hexv(int c)
{
    return c >= '0' && c <= '9' ? c - '0' : c >= 'a' && c <= 'f' ? c - 'a' + 10 : c >= 'A' && c <= 'F' ? c - 'A' + 10 : -1;
}

static void cic_input_line(char *s)
{
    Tel t = { 0 };
    if (s[0] == 'v' && s[1] == ' ') {                  /* "v <decivolts>": battery voltage on the IOC (channel 2) */
        cic_ioc_volt = (int)strtol(s + 2, NULL, 10);
        qemu_log_mask(LOG_UNIMP, "cic: battery voltage %d.%d V\n", cic_ioc_volt / 10, cic_ioc_volt % 10);
        if (in_dbg) {
            fprintf(stderr, "cic: battery voltage %d.%d V\n", cic_ioc_volt / 10, cic_ioc_volt % 10);
        }
        return;
    }
    bool ioc = s[0] == 'c' && s[1] == ' ' && s[2] >= '1' && s[2] <= '8' && s[3] == ' ';
    uint8_t ch = ioc ? s[2] - '0' : 0;                 /* "c <channel> <hex>": message of the IOC on this IPC channel */
    if (!ioc && (s[0] != 't' || s[1] != ' ')) {
        return;
    }
    for (s += ioc ? 4 : 2; *s && t.len < TEL_MAX; ) {
        if (*s == ' ') {
            s++;
            continue;
        }
        int h = hexv(s[0]), l = hexv(s[1]);
        if (h < 0 || l < 0) {
            return;
        }
        t.d[t.len++] = h << 4 | l;
        s += 2;
    }
    if (ioc) {
        cic_ioc_send(ch, t.d, t.len);
        return;
    }
    if (t.len < 4) {
        return;
    }
    qemu_mutex_lock(&tel_lock);
    if (telq_w - telq_r < TEL_Q) {
        telq[telq_w++ % TEL_Q] = t;
    }
    qemu_mutex_unlock(&tel_lock);
    if (in_dbg) {
        fprintf(stderr, "cic: telegram queued (%u bytes)\n", t.len);
    }
}

#ifndef _WIN32
static void cic_input_read(void *opaque)
{
    char b[4096], *save = NULL;
    ssize_t n = recv(in_fd, b, sizeof(b) - 1, 0);
    if (n <= 0) {
        return;
    }
    b[n] = 0;
    for (char *l = cic_strtok_r(b, "\r\n", &save); l; l = cic_strtok_r(NULL, "\r\n", &save)) {
        cic_input_line(l);
    }
}
#else
/* Windows: dedicated thread with blocking recv() instead of qemu_set_fd_handler (the queue is already guarded by tel_lock) */
static void *cic_input_thread(void *opaque)
{
    for (;;) {
        char b[4096], *save = NULL;
        int n = recv(in_fd, b, sizeof(b) - 1, 0);
        if (n < 0) {
            int e = WSAGetLastError();
            if (e == WSAECONNRESET || e == WSAEMSGSIZE || e == WSAEINTR) {
                continue;
            }
            break;
        }
        if (n == 0) {
            continue;                                    /* empty datagram */
        }
        b[n] = 0;
        for (char *l = cic_strtok_r(b, "\r\n", &save); l; l = cic_strtok_r(NULL, "\r\n", &save)) {
            cic_input_line(l);
        }
    }
    return NULL;
}
#endif

/* one line "<tag> <hex>" to the CIC_OUTPUT socket, if any */
static void cic_output_line(const char *tag, const uint8_t *d, unsigned len)
{
    char line[16 + TEL_MAX * 2];
    int n = snprintf(line, sizeof(line), "%s ", tag);
    for (unsigned i = 0; i < MIN(len, TEL_MAX); i++) {
        n += snprintf(line + n, sizeof(line) - n, "%02x", d[i]);
    }
    if (in_dbg) {
        fprintf(stderr, "cic: sent: %s\n", line);
    }
#ifdef _WIN32
    if (out_fd >= 0 && out_addr.sin_port) {
        /* the output socket is non-blocking (cic_input_init); the result is ignored, as on POSIX */
        sendto(out_fd, line, n, 0, (const struct sockaddr *)&out_addr, sizeof(out_addr));
    }
#else
    if (out_fd >= 0 && out_addr.sun_path[0]) {
        sendto(out_fd, line, n, MSG_DONTWAIT, (struct sockaddr *)&out_addr, sizeof(out_addr));
    }
#endif
}

void cic_ioc_received(uint8_t ch, const uint8_t *d, unsigned len)
{
    char tag[8];
    snprintf(tag, sizeof(tag), "c %u", ch);
    cic_output_line(tag, d, len);
}

static bool cic_hypercall(CPUSH4State *env)
{
    uint32_t r0 = env->gregs[0], ret = 0;
    if ((r0 & 0xffff0000) != 0x1de30000) {
        return false;
    }
    switch (r0 & 0xffff) {
    case 0:
        if (env->gregs[4] != hc_this || !hc_buf) {
            hc_this = env->gregs[4];
            hc_buf = env->gregs[5];
            ret = 2;
            fprintf(stderr, "cic: controller input active in HmiMain (this=%08x)\n", hc_this);
        } else {
            ret = env->gregs[5] == hc_buf ? 0 : 1;
        }
        break;
    case 1:
        qemu_mutex_lock(&tel_lock);
        if (telq_r != telq_w) {
            tel_cur = telq[telq_r++ % TEL_Q];
            ret = tel_cur.len;
        }
        qemu_mutex_unlock(&tel_lock);
        if (ret && in_dbg) {
            fprintf(stderr, "cic: telegram delivered to HmiMain:");
            for (int i = 0; i < tel_cur.len; i++) {
                fprintf(stderr, " %02x", tel_cur.d[i]);
            }
            fprintf(stderr, "\n");
        }
        break;
    case 2: {
        uint32_t o = env->gregs[4];
        for (int i = 3; i >= 0; i--) {
            ret = ret << 8 | (o + i < tel_cur.len ? tel_cur.d[o + i] : 0);
        }
        break;
    }
    case 3:                                     /* HMI send to 0xE5: start (r4 = size) */
        tx_len = MIN(env->gregs[4], TEL_MAX);
        memset(tx_buf, 0, sizeof(tx_buf));
        break;
    case 4:                                     /* byte r5 at offset r4 */
        if (env->gregs[4] < tx_len) {
            tx_buf[env->gregs[4]] = env->gregs[5];
        }
        break;
    case 5:                                     /* end: forward to IDEmu */
        cic_output_line("x", tx_buf, tx_len);     /* telegram for FBlock 0xE5 */
        break;
    default:
        return false;
    }
    env->gregs[0] = ret;
    return true;
}

static void cic_input_init(void)
{
    const char *path = getenv("CIC_INPUT");
    qemu_mutex_init(&tel_lock);
    in_dbg = getenv("CIC_INPUT_DEBUG") != NULL;
    sh4_cic_hypercall = cic_hypercall;
#ifdef _WIN32
    {
        WSADATA wsa;
        WSAStartup(MAKEWORD(2, 2), &wsa);                /* reference counted: safe even if QEMU has already called it */
    }
    {
        const char *op = getenv("CIC_OUTPUT");
        if (op && *op && cic_parse_addr(op, &out_addr)) {
            out_fd = (int)socket(AF_INET, SOCK_DGRAM, 0);
            if (out_fd >= 0) {
                u_long nb = 1;
                ioctlsocket(out_fd, FIONBIO, &nb);       /* no MSG_DONTWAIT on Windows */
            }
        }
    }
    if (!path || !*path) {
        return;
    }
    {
        struct sockaddr_in sa;
        if (!cic_parse_addr(path, &sa)) {
            error_report("cic: invalid CIC_INPUT (expected 127.0.0.1:port): %s", path);
            return;
        }
        in_fd = (int)socket(AF_INET, SOCK_DGRAM, 0);
        if (in_fd < 0 || bind(in_fd, (struct sockaddr *)&sa, sizeof(sa)) < 0) {
            error_report("cic: could not open %s", path);
            if (in_fd >= 0) {
                closesocket(in_fd);
            }
            in_fd = -1;
            return;
        }
        qemu_thread_create(&in_thread, "cic-input", cic_input_thread, NULL, QEMU_THREAD_DETACHED);
    }
#else
    {
        const char *op = getenv("CIC_OUTPUT");
        if (op && *op && strlen(op) < sizeof(out_addr.sun_path)) {
            out_addr.sun_family = AF_UNIX;
            strcpy(out_addr.sun_path, op);
            out_fd = socket(AF_UNIX, SOCK_DGRAM, 0);
        }
    }
    if (!path || !*path) {
        return;
    }
    struct sockaddr_un sa = { .sun_family = AF_UNIX };
    if (strlen(path) >= sizeof(sa.sun_path)) {
        error_report("cic: CIC_INPUT path too long");
        return;
    }
    strcpy(sa.sun_path, path);
    unlink(path);
    in_fd = socket(AF_UNIX, SOCK_DGRAM, 0);
    if (in_fd < 0 || bind(in_fd, (struct sockaddr *)&sa, sizeof(sa)) < 0) {
        error_report("cic: could not open %s", path);
        if (in_fd >= 0) {
            close(in_fd);
        }
        in_fd = -1;
        return;
    }
    fcntl(in_fd, F_SETFL, fcntl(in_fd, F_GETFL) | O_NONBLOCK);
    qemu_set_fd_handler(in_fd, cic_input_read, NULL, NULL);
#endif
}

/* ------------------------------------------------------------------ snapshot (cic_snap.c) */
static void asid_slots_clear(CPUSH4State *env)
{
    env->slot_clock = 0;
    memset(env->slot_asid, 0, sizeof(env->slot_asid));
    memset(env->slot_used, 0, sizeof(env->slot_used));
    cpu_sh4_shadow_clear(env);
}

static void cic_board_snap(CicSnapIO *io, void *opaque)
{
    CPUSH4State *env = &cic.cpu->env;
    /* everything up to end_reset_fields is plain data, no pointers */
    cic_snap_buf(io, env, offsetof(CPUSH4State, end_reset_fields));
    CIC_SNAP(io, env->in_sleep);
    if (cic_snap_loading(io)) {
        CPU(cic.cpu)->halted = 0;
        asid_slots_clear(env);
        while (env->movcal_backup) {
            memory_content *n = env->movcal_backup->next;
            g_free(env->movcal_backup);
            env->movcal_backup = n;
        }
        env->movcal_backup_tail = &env->movcal_backup;
    }
    CIC_SNAP(io, cic.ccr); CIC_SNAP(io, cic.pascr); CIC_SNAP(io, cic.irmcr);
    CIC_SNAP(io, cic.qacr); CIC_SNAP(io, cic.basr);
    qemu_mutex_lock(&tel_lock);
    CIC_SNAP(io, telq); CIC_SNAP(io, telq_r); CIC_SNAP(io, telq_w); CIC_SNAP(io, tel_cur);
    qemu_mutex_unlock(&tel_lock);
    CIC_SNAP(io, hc_this); CIC_SNAP(io, hc_buf); CIC_SNAP(io, tx_buf); CIC_SNAP(io, tx_len);
}

/* ------------------------------------------------------------------ machine */
typedef struct ResetData { SuperHCPU *cpu; uint32_t vector; } ResetData;

static void main_cpu_reset(void *opaque)
{
    ResetData *s = opaque;
    cpu_reset(CPU(s->cpu));
    s->cpu->env.pc = s->vector;
    asid_slots_clear(&s->cpu->env);
    hc_this = hc_buf = 0;
    cic_idle_reset();
}

static void cic_init(MachineState *machine)
{
    MemoryRegion *sysmem = get_system_memory();
    MemoryRegion *ram = g_new(MemoryRegion, 1);
    SuperHCPU *cpu = SUPERH_CPU(cpu_create(machine->cpu_type));
    ResetData *rd = g_new0(ResetData, 1);

    cic.cpu = cpu;
    rd->cpu = cpu; rd->vector = cpu->env.pc;
    qemu_register_reset(main_cpu_reset, rd);

    /* 256 MB in area 2 (0x08000000); anything beyond goes to the second DDR bank at 0x58000000 (as the QNX startup declares it) */
    {
        uint64_t first = MIN(machine->ram_size, 256 * MiB);
        memory_region_init_ram(ram, NULL, "cic.ram", first, &error_fatal);
        memory_region_add_subregion(sysmem, RAM_BASE, ram);
        if (machine->ram_size > first) {
            MemoryRegion *ram2 = g_new(MemoryRegion, 1);
            memory_region_init_ram(ram2, NULL, "cic.ram2", machine->ram_size - first, &error_fatal);
            memory_region_add_subregion(sysmem, 0x58000000, ram2);
        }
    }

    cic_oc = g_new(MemoryRegion, 1);
    memory_region_init(cic_oc, NULL, "sh7785-onchip", 0x100000000ULL);
    {
        MemoryRegion *p4 = g_new(MemoryRegion, 1), *a7 = g_new(MemoryRegion, 1);
        memory_region_init_alias(p4, NULL, "oc-p4", cic_oc, 0xe0000000ULL, 0x20000000);
        memory_region_add_subregion(sysmem, 0xe0000000, p4);
        memory_region_init_alias(a7, NULL, "oc-a7", cic_oc, 0x1c000000ULL, 0x04000000);
        memory_region_add_subregion(sysmem, 0x1c000000, a7);
    }
    /* CPU registers: 0xFF000000 (and the physical mirror 0x1F000000) */
    memory_region_init_io(&cic.ccn, NULL, &ccn_ops, NULL, "cic-ccn", 0x80);
    cic_map_dual(&cic.ccn, 0xff000000);
    memory_region_init_io(&cic.mmct, NULL, &mmct_ops, NULL, "cic-mmct", 0x08000000);
    memory_region_add_subregion(sysmem, 0xf0000000, &cic.mmct);

    /* 128 MB NOR at 0x0 (S29GL01GP, AMD CFI, 16 bits, 128 KB sectors): IPL/IFS/IFS2/EFS_RO */
    {
        DriveInfo *dinfo = drive_get(IF_PFLASH, 0, 0);
        pflash_cfi02_register(0x0, "cic.flash", 128 * MiB, dinfo ? blk_by_legacy_dinfo(dinfo) : NULL,
                              128 * KiB, 1, 2, 0x0001, 0x227e, 0x2228, 0x2201, 0x555, 0x2aa, 0);
    }

    cic_soc_init(sysmem, cpu, machine);
    cic_input_init();
    cic_snap_register(cic_board_snap, NULL);
}

static void cic_machine_init(MachineClass *mc)
{
    mc->desc = "BMW CIC High (CIC, Harman L6) - SH7785";
    mc->init = cic_init;
    mc->default_cpu_type = TYPE_SH7785_CPU;
    mc->default_ram_size = 256 * MiB;
    mc->default_ram_id = "cic.ram.default";
}

DEFINE_MACHINE("cic", cic_machine_init)
