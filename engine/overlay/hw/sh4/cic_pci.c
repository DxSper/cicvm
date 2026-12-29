/*
 * IDEmu CIC: board PCI. SH7785 bridge (PCIC at 0xFE040000, config via PAR=+0x1c0 / PDR=+0x220),
 * Harman's Xilinx FPGA (10EE:7534) and Fujitsu Carmine (10CF:202B), at first only as plain memory/registers.
 * SPDX-License-Identifier: GPL-2.0-or-later
 */
#include "qemu/osdep.h"
#include "qemu/cutils.h"
#ifdef _WIN32
#include <windows.h>        /* CreateFileMapping/MapViewOfFile for the frame file (osdep.h already includes it; explicit for clarity) */
#else
#include <sys/mman.h>
#endif
#include "cpu.h"
#include "ui/console.h"
#include "system/runstate.h"
#include "qemu/log.h"
#include "qemu/error-report.h"
#include "qemu/main-loop.h"
#include "qemu/timer.h"
#include "qapi/error.h"
#include "hw/core/sysbus.h"
#include "hw/core/irq.h"
#include "hw/core/qdev-properties.h"
#include "hw/sh4/sh.h"
#include "hw/pci/pci_device.h"
#include "hw/pci/pci_host.h"
#include "system/system.h"
#include "qemu/timer.h"
#include "qom/object.h"
#include "cic.h"
#include "migration/vmstate.h"
#include "monitor/hmp.h"
#include "monitor/monitor.h"
#include "monitor/qdev.h"
#include "qobject/qdict.h"
#include "hw/sh4/cic_snap.h"

/* Slots 3, 4 and 6 share IRL 0 in pci.cfg; which one holds the DSP makes no difference to its driver. */
enum { SLOT_FPGA = 1, SLOT_USB = 2, SLOT_DSP = 3, SLOT_CARMINE = 5 };

#define TYPE_CIC_PCIC "cic-pcic"
OBJECT_DECLARE_SIMPLE_TYPE(CicPcic, CIC_PCIC)

struct CicPcic {
    PCIHostState parent_obj;
    PCIDevice *dev;
    qemu_irq irq[PCI_NUM_PINS];
    MemoryRegion regs;
    MemoryRegion pcimem;
    MemoryRegion win, win2;
    uint32_t par;
    uint32_t regfile[0x100];     /* 0x100..0x1bc and 0x1d0..: PCIC registers kept as RAM */
};

static uint64_t pcic_read(void *p, hwaddr a, unsigned size)
{
    CicPcic *s = p;
    PCIHostState *phb = PCI_HOST_BRIDGE(s);
    switch (a) {
    case 0 ... 0xfc:
        return ldl_le_p(s->dev->config + a);
    case 0x1c0: return s->par;
    case 0x220: {
        /* absent device reads 0 (as on the real PCIC with this driver), not 0xffffffff */
        PCIDevice *pd = pci_find_device(phb->bus, (s->par >> 16) & 0xff, (s->par >> 8) & 0xff);
        return pd ? pci_data_read(phb->bus, s->par, 4) : 0;
    }
    default:
        qemu_log_mask(LOG_UNIMP, "pcic: R %03x = %08x\n", (unsigned)a, a < 0x400 ? s->regfile[a >> 2] : 0);
        if (a < 0x400) {
            return s->regfile[a >> 2];
        }
        return 0;
    }
}

static void pcic_write(void *p, hwaddr a, uint64_t v, unsigned size)
{
    CicPcic *s = p;
    PCIHostState *phb = PCI_HOST_BRIDGE(s);
    switch (a) {
    case 0 ... 0xfc:
        stl_le_p(s->dev->config + a, v);
        break;
    case 0x1c0: s->par = v; break;
    case 0x220:
        pci_data_write(phb->bus, s->par, v, 4); break;
    default:
        qemu_log_mask(LOG_UNIMP, "pcic: W %03x = %08x\n", (unsigned)a, (unsigned)v);
        if (a < 0x400) {
            s->regfile[a >> 2] = v;
        }
    }
}

static const MemoryRegionOps pcic_ops = {
    .read = pcic_read, .write = pcic_write, .endianness = DEVICE_NATIVE_ENDIAN,
    .valid = { .min_access_size = 4, .max_access_size = 4 },
};

static int pcic_map_irq(PCIDevice *d, int irq_num)
{
    static const int lines[] = { [SLOT_FPGA] = 0, [SLOT_USB] = 2, [SLOT_DSP] = 3, [SLOT_CARMINE] = 1 };
    return PCI_SLOT(d->devfn) < ARRAY_SIZE(lines) ? lines[PCI_SLOT(d->devfn)] : 0;
}

static void pcic_set_irq(void *opaque, int irq_num, int level)
{
    qemu_irq *pic = opaque;
    qemu_set_irq(pic[irq_num], level);
}

static void pcic_snap(CicSnapIO *io, void *opaque)
{
    CicPcic *s = opaque;
    CIC_SNAP(io, s->par); CIC_SNAP(io, s->regfile);
    cic_snap_buf(io, s->dev->config, 0x100);
}

static void pcic_realize(DeviceState *dev, Error **errp)
{
    SysBusDevice *sbd = SYS_BUS_DEVICE(dev);
    CicPcic *s = CIC_PCIC(dev);
    PCIHostState *phb = PCI_HOST_BRIDGE(s);
    for (int i = 0; i < PCI_NUM_PINS; i++) {
        sysbus_init_irq(sbd, &s->irq[i]);
    }
    memory_region_init(&s->pcimem, OBJECT(s), "cic-pci-mem", 0x100000000ULL);
    memory_region_init_alias(&s->win, OBJECT(s), "cic-pci-win", &s->pcimem, 0xd0000000ULL, 0x10000000);
    memory_region_add_subregion_overlap(get_system_memory(), 0xd0000000, &s->win, 1);   /* 32-bit addressing: physical = PCI address */
    phb->bus = pci_register_root_bus(dev, "pci", pcic_set_irq, pcic_map_irq, s->irq,
                                     &s->pcimem, get_system_io(),
                                     PCI_DEVFN(0, 0), PCI_NUM_PINS, TYPE_PCI_BUS);
    memory_region_init_io(&s->regs, OBJECT(s), &pcic_ops, s, "cic-pcic", 0x400);
    sysbus_init_mmio(sbd, &s->regs);
    s->dev = pci_create_simple(phb->bus, PCI_DEVFN(0, 0), "cic-pcic-bridge");
    cic_snap_register(pcic_snap, s);
}

static void pcic_class_init(ObjectClass *oc, const void *data)
{
    DeviceClass *dc = DEVICE_CLASS(oc);
    dc->realize = pcic_realize;
}

/* ---- PCI side of the bridge (slot 0) */
static void bridge_class_init(ObjectClass *oc, const void *data)
{
    PCIDeviceClass *k = PCI_DEVICE_CLASS(oc);
    DeviceClass *dc = DEVICE_CLASS(oc);
    k->vendor_id = 0x1912;           /* Renesas */
    k->device_id = 0x0002;           /* SH7785 PCIC */
    k->class_id = PCI_CLASS_BRIDGE_HOST;
    dc->user_creatable = false;
}

/* ---- simple memory devices (FPGA, Carmine) */
typedef struct CicPciMem {
    PCIDevice parent_obj;
    MemoryRegion bar0, bar1;
    uint32_t *regs;
    uint8_t *vram;
    QemuConsole *con;
} CicPciMem;

/* FPGA: 16 MB register bank with logging; initial values in fpga_init_regs() */
static void fpga_init_regs(uint32_t *r)
{
    r[0x24 / 4] = 0x00010D00;       /* FPGA version (sysregs-l6-7534.cfg) */
    /* experiments: CIC_FPGA_INIT="off=val,off=val" (hex) */
    const char *e = getenv("CIC_FPGA_INIT");
    while (e && *e) {
        char *end; unsigned long o = strtoul(e, &end, 16);
        if (*end != '=') break;
        unsigned long v = strtoul(end + 1, &end, 16);
        if (o < 0x1000000) r[o / 4] = v;
        e = (*end == ',') ? end + 1 : end;
    }
}


/*
 * FPGA IPC core (BAR0+0xB0000) and the IOC (ST10) on the other side, modeled at the dev-ipc link level:
 *   +0x10 data window (read = next received frame, 4 bytes per word; write = frame to send)
 *   +0x14 command (write): 0x01 start reading the frame, 0x02 clear the TX buffer, 0x10 send the frame,
 *                          0x40 release the frame read, 0x20 / 0x80 acknowledge status bits 5 / 7
 *   +0x18 status:  bit 5 = frame received (RX), bit 7 = send complete (TX)
 *   +0x1c interrupt mask (bits 5 and 7)
 * Frame: [len][channel][b2][b3] + data, len+2 bytes in total. Channel 0 = control; type 0x10 = client list:
 * b2 = 0x10, b3 = n, then n entries [channel, number of clients, flow(1 = enabled), 0].
 */
#define IPC_FRAMES 64
#define IPC_MAXLEN 300
typedef struct { uint8_t d[IPC_MAXLEN]; int n; } IpcFrame;
static struct {
    CicPciMem *dev;
    uint32_t status, mask;
    IpcFrame rx[IPC_FRAMES];
    int rxh, rxt, rxc;                   /* IOC -> CPU frame queue */
    int rdpos;                           /* read position in the front frame */
    uint8_t held;                        /* bit c - 1: the driver's queue for channel c is full */
    uint8_t tx[IPC_MAXLEN + 8];
    int txn;
    bool ioc_up;
    QEMUTimer *t_txdone, *t_ioc, *t_ch2, *t_late, *t_waiting;
    IpcFrame late[8];                    /* delayed IOC replies (EEPROM etc.) */
    int late_n;
    int ioc_pending;                     /* IOC replies to send */
} ipc;

static void ipc_reset(void);

static void ipc_irq(void)
{
    if (ipc.dev) {
        qemu_log_mask(LOG_UNIMP, "ipc: irq=%d status=%02x mask=%02x\n", (ipc.status & ipc.mask) != 0, ipc.status, ipc.mask);
        pci_set_irq(PCI_DEVICE(ipc.dev), (ipc.status & ipc.mask) != 0);
    }
}

static void ipc_rx_push(const uint8_t *f, int n)
{
    if (ipc.rxc >= IPC_FRAMES || n > IPC_MAXLEN) {
        return;
    }
    memcpy(ipc.rx[ipc.rxt].d, f, n);
    ipc.rx[ipc.rxt].n = n;
    ipc.rxt = (ipc.rxt + 1) % IPC_FRAMES;
    ipc.rxc++;
    ipc.status |= 0x20;
    ipc_irq();
}

/* IOC client list: channel 0 = brings up communication, channels 1..8 with 1 client each */
static void ioc_send_list(void)
{
    uint8_t f[4 + 4 * 9];
    f[0] = 4 * 9 + 2; f[1] = 0; f[2] = 0x10; f[3] = 9;
    for (int c = 0; c < 9; c++) {
        f[4 + 4 * c] = c; f[5 + 4 * c] = 1; f[6 + 4 * c] = 1; f[7 + 4 * c] = 0;
    }
    ipc_rx_push(f, sizeof(f));
}

static void ipc_ioc_tick(void *o)
{
    ioc_send_list();
}

/*
 * Channel 2 (on/off): 9-byte messages in both directions. [0]=0x12 version, [1]=wake-up reason, [3]=external state
 * (bits 0-3 MOST, bit 4 CAN), [4]=IOC Ethernet (1/2), [5]=raw voltage, [6]=event (0 = none), [7]=event parameter.
 */
volatile int cic_ioc_volt;

static void ipc_ch2_tick(void *o)
{
    uint8_t f[2 + 9] = { 9, 2, 0x12, 0x06, 0x00, 0x00, 0x01, 0x74, 0x00, 0x00, 0x02 };
    if (getenv("CIC_WUR")) {
        f[3] = strtoul(getenv("CIC_WUR"), NULL, 0);          /* wake-up reason */
    }
    if (getenv("CIC_IOC3")) {
        f[5] = strtoul(getenv("CIC_IOC3"), NULL, 0);         /* external state (MOST/CAN) */
    }
    if (cic_ioc_volt > 0) {
        f[7] = cic_ioc_volt > 255 ? 255 : cic_ioc_volt;     /* battery voltage (0.1 V), set at run time ("v <decivolts>" on CIC_INPUT) */
    } else if (getenv("CIC_VOLT")) {
        f[7] = strtoul(getenv("CIC_VOLT"), NULL, 0);
    }
    if (ipc.rxc >= 8) {
        /* the driver stopped reading (dev-ipc died at shutdown): drop the queue and release the interrupt line */
        ipc.rxh = ipc.rxt = ipc.rxc = 0;
        ipc.rdpos = 0;
        ipc.status &= ~0x20u;
        ipc_irq();
        return;
    }
    ipc_rx_push(f, sizeof(f));
    /* the real IOC reports its state periodically; the app times out after more than ~1.5 s without a message */
    timer_mod(ipc.t_ch2, qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL) + 250 * SCALE_MS);
}

static void ipc_txdone_tick(void *o)
{
    ipc.status |= 0x80;
    ipc_irq();
}


/* delayed replies: the IOC takes a few ms to answer */
static void ipc_late_tick(void *o)
{
    for (int i = 0; i < ipc.late_n; i++) {
        ipc_rx_push(ipc.late[i].d, ipc.late[i].n);
    }
    ipc.late_n = 0;
}

static void ipc_push_late(uint8_t ch, const uint8_t *payload, int n)
{
    if (ipc.late_n >= 8 || n + 2 > IPC_MAXLEN) {
        return;
    }
    IpcFrame *f = &ipc.late[ipc.late_n++];
    f->d[0] = n; f->d[1] = ch;
    memcpy(f->d + 2, payload, n);
    f->n = n + 2;
    if (!timer_pending(ipc.t_late)) {
        timer_mod(ipc.t_late, qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL) + 2 * SCALE_MS);
    }
}

/*
 * Channel 6 (tunnel): the first payload byte selects the subchannel (3 = E2P, the EEPROM behind the IOC).
 * vdev-eeprom sends [cmd, addr_lo, addr_hi, len, chk] (cmd 1 = read, 2 = write) and expects back
 *   (1) a 5-byte ACK: [0xAA, ...]   (2) a data message [3, addr_lo, addr_hi, len, data...].
 */
/* The guest addresses the EEPROM up to about 0x12fc. */
#define E2P_SIZE 0x2000
static uint8_t e2p[E2P_SIZE];

enum { E2P_PASS = 0, E2P_FAIL = 1, E2P_TRUNC = 2 };

static unsigned e2p_wr_count; /* writes seen so far (incremented before deciding) */

/*
 * Faults are armed from the monitor (cic_e2p arm). Directives, separated by ';':
 *   fail | fail_next | fail_addr <lo> <hi> | trunc <n> | pause <nth write> | pass
 *   nak | drop    how a failed write answers: refused, or acknowledged but not stored
 * "A => B" switches from A to B right after the first fault injected by A.
 */
static char e2p_mem_ctl[512];
static GString *e2p_trace;
static unsigned e2p_injected;
#define E2P_TRACE(...) do { if (e2p_trace && e2p_trace->len < 1024 * 1024) { g_string_append_printf(e2p_trace, __VA_ARGS__); } } while (0)

static void e2p_ctl_line(char *line, unsigned addr, unsigned len, int *action, int *drop, unsigned *trunc_len, int *oneshot);

static void e2p_mem_apply(unsigned addr, unsigned len, int *action, int *drop, unsigned *trunc_len)
{
    char stage[sizeof(e2p_mem_ctl)], *next;
    int oneshot = 0, before = *action;
    if (!e2p_mem_ctl[0]) {
        return;
    }
    pstrcpy(stage, sizeof(stage), e2p_mem_ctl);
    next = strstr(stage, "=>");
    if (next) {
        *next = 0;
        next += 2;
    }
    for (char *l = stage, *e; l; l = e) {
        e = strchr(l, ';');
        if (e) {
            *e++ = 0;
        }
        e2p_ctl_line(l, addr, len, action, drop, trunc_len, &oneshot);
    }
    if (*action != E2P_PASS && *action != before && (next || oneshot)) {
        pstrcpy(e2p_mem_ctl, sizeof(e2p_mem_ctl), next ? next : "pass");
    }
}

static void e2p_ctl_line(char *line, unsigned addr, unsigned len, int *action, int *drop, unsigned *trunc_len, int *oneshot)
{
    {
        char *tok = strtok(line, " \t\r\n");
        if (!tok) {
            return;
        }
        if (!strcmp(tok, "pass")) {
            *action = E2P_PASS;
        } else if (!strcmp(tok, "fail")) {
            *action = E2P_FAIL;
        } else if (!strcmp(tok, "fail_next")) {
            *action = E2P_FAIL;
            *oneshot = 1;
        } else if (!strcmp(tok, "nak")) {
            *drop = 0;
        } else if (!strcmp(tok, "drop")) {
            *drop = 1;
        } else if (!strcmp(tok, "trunc")) {
            char *a = strtok(NULL, " \t\r\n");
            *action = E2P_TRUNC;
            *trunc_len = a ? (unsigned)strtoul(a, NULL, 0) : 0;
        } else if (!strcmp(tok, "pause")) {     /* freeze the machine at the n-th write ("cont" resumes) */
            char *a = strtok(NULL, " \t\r\n");
            if (a && strtoul(a, NULL, 0) == e2p_wr_count) {
                qemu_system_vmstop_request_prepare();
                qemu_system_vmstop_request(RUN_STATE_PAUSED);
            }
        } else if (!strcmp(tok, "fail_addr")) {
            char *a = strtok(NULL, " \t\r\n");
            char *b = strtok(NULL, " \t\r\n");
            if (a && b) {
                unsigned lo = (unsigned)strtoul(a, NULL, 0);
                unsigned hi = (unsigned)strtoul(b, NULL, 0);
                if (addr <= hi && addr + len > lo) {
                    *action = E2P_FAIL;
                }
            }
        }
    }
}

/* What happens to this write: E2P_PASS, E2P_FAIL or E2P_TRUNC. */
static int e2p_fault_decide(unsigned addr, unsigned len, int *drop, unsigned *trunc_len)
{
    int action = E2P_PASS;

    *drop = 0;
    *trunc_len = 0;
    e2p_mem_apply(addr, len, &action, drop, trunc_len);
    return action;
}

static void ioc_tunnel_rx(const uint8_t *p, int n)
{
    if (n < 6 || p[0] != 3) {
        return;
    }
    unsigned cmd = p[1], addr = p[2] | (p[3] << 8), len = p[4];
    uint8_t ack[1 + 5] = { 3, 0xAA, 0x00, 0x00, 0x00, 0x01 };
    qemu_log_mask(LOG_UNIMP, "ipc: E2P cmd=%u addr=0x%x len=%u\n", cmd, addr, len);
    if (cmd == 1) {
        E2P_TRACE("R %x %u t=%.3f\n", addr, len, qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL) / 1e6);
        uint8_t d[1 + 4 + 255];
        d[0] = 3; d[1] = 3; d[2] = addr & 0xff; d[3] = addr >> 8; d[4] = len;
        for (unsigned i = 0; i < len; i++) {
            d[5 + i] = e2p[(addr + i) % E2P_SIZE];
        }
        ipc_push_late(6, ack, sizeof(ack));
        ipc_push_late(6, d, 5 + len);
    } else if (cmd == 2) {
        int drop = 0, action;
        unsigned trunc_len = 0, store;

        e2p_wr_count++;
        action = e2p_fault_decide(addr, len, &drop, &trunc_len);

        E2P_TRACE("W %x %u t=%.3f %s", addr, len, qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL) / 1e6, action == E2P_PASS ? "ok" : action == E2P_TRUNC ? "trunc" : drop ? "drop" : "nak");
        E2P_TRACE("\n");
        e2p_injected += action != E2P_PASS;
        if (action == E2P_FAIL) {
            if (drop) {
                /* DROP: acknowledge (0xAA) but discard the data -> the writer's readback fails */
                qemu_log_mask(LOG_UNIMP,
                    "ipc: E2P FAULT (drop) write#%u addr=0x%x len=%u: ACK without storing\n",
                    e2p_wr_count, addr, len);
                ipc_push_late(6, ack, sizeof(ack));
            } else {
                /* NAK: return 0x55 -> the guest write() fails */
                uint8_t nak[1 + 5] = { 3, 0x55, 0x00, 0x00, 0x00, 0x01 };
                qemu_log_mask(LOG_UNIMP,
                    "ipc: E2P FAULT (nak) write#%u addr=0x%x len=%u\n",
                    e2p_wr_count, addr, len);
                ipc_push_late(6, nak, sizeof(nak));
            }
            return;
        }

        store = len;
        if (action == E2P_TRUNC && trunc_len < len) {
            store = trunc_len;
            qemu_log_mask(LOG_UNIMP,
                "ipc: E2P FAULT (trunc) write#%u addr=0x%x len=%u -> stores only %u\n",
                e2p_wr_count, addr, len, store);
        }
        for (unsigned i = 0; i < store && 5 + i < (unsigned)n; i++) {
            e2p[(addr + i) % E2P_SIZE] = p[5 + i];
        }
        ipc_push_late(6, ack, sizeof(ack));
    } else if (cmd == 0xAA || cmd == 0x55) {
        /* echo of the guest's own ACK/NAK */
    } else {
        char hex[3 * 16 + 1];
        int m = n < 16 ? n : 16;
        for (int i = 0; i < m; i++) {
            snprintf(hex + 3 * i, 4, "%02x ", p[i]);
        }
        hex[3 * m] = 0;
        qemu_log_mask(LOG_UNIMP,
            "ipc: E2P UNKNOWN cmd=%u (n=%d) data: %s  <-- possible FLUSH?\n",
            cmd, n, hex);
    }
}

/*
 * Messages from outside wait here and leave one at a time, as on the real link: the driver has the time to say that its
 * queue is full.
 */
#define IOC_GAP_MS 3
static GQueue ioc_waiting = G_QUEUE_INIT;
static GMutex ioc_waiting_lock;

static IpcFrame *ioc_next(void)
{
    IpcFrame *f = NULL;
    g_mutex_lock(&ioc_waiting_lock);
    for (GList *l = ioc_waiting.head; l; l = l->next) {
        IpcFrame *w = l->data;
        if (!(ipc.held >> (w->d[1] - 1) & 1)) {
            f = w;
            g_queue_delete_link(&ioc_waiting, l);
            break;
        }
    }
    g_mutex_unlock(&ioc_waiting_lock);
    return f;
}

static void ioc_deliver(void *o)
{
    if (timer_pending(ipc.t_waiting)) {
        return;
    }
    bool busy = ipc.rxc >= 4;
    IpcFrame *f = busy ? NULL : ioc_next();
    if (f) {
        ipc_rx_push(f->d, f->n);
        g_free(f);
    }
    if (f || busy) {
        timer_mod(ipc.t_waiting, qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL) + IOC_GAP_MS * SCALE_MS);
    }
}

/* Called from the input thread. Bottom halves run in any order, so the frame is queued here and only delivered there. */
void cic_ioc_send(uint8_t ch, const uint8_t *d, unsigned len)
{
    if (!len || len > 254) {
        return;
    }
    IpcFrame *f = g_new0(IpcFrame, 1);
    f->d[0] = len;
    f->d[1] = ch;
    memcpy(f->d + 2, d, len);
    f->n = len + 2;
    g_mutex_lock(&ioc_waiting_lock);
    bool room = ipc.ioc_up && g_queue_get_length(&ioc_waiting) < 1024;
    if (room) {
        g_queue_push_tail(&ioc_waiting, f);
    }
    g_mutex_unlock(&ioc_waiting_lock);
    if (room) {
        aio_bh_schedule_oneshot(qemu_get_aio_context(), ioc_deliver, NULL);
    } else {
        g_free(f);
    }
}

static void ipc_tx_commit(void)
{
    int len = ipc.txn >= 1 ? ipc.tx[0] + 2 : 0;
    qemu_log_mask(LOG_UNIMP, "ipc: TX frame len=%d ch=%d b2=%02x b3=%02x (%d bytes written)\n",
                  len, ipc.tx[1], ipc.tx[2], ipc.tx[3], ipc.txn);
    if (qemu_loglevel_mask(LOG_UNIMP)) {
        char hex[3 * 64 + 1];
        int n = MIN(ipc.txn, 64);
        for (int i = 0; i < n; i++) {
            snprintf(hex + 3 * i, 4, "%02x ", ipc.tx[i]);
        }
        hex[3 * n] = 0;
        qemu_log_mask(LOG_UNIMP, "ipc: TX data %s\n", hex);
    }
    if (len >= 4 && ipc.tx[1] == 0 && ipc.tx[2] == 0x10 && !ipc.ioc_up) {
        ipc.ioc_up = true;                           /* the IOC answers the first list with its own */
        timer_mod(ipc.t_ioc, qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL) + 20 * SCALE_MS);
    }
    if (len >= 4 && ipc.tx[1] == 0 && ipc.tx[2] == 0x10) {
        ipc.held = 0;
        for (int i = 4; i + 4 <= len; i += 4) {
            if (ipc.tx[i] >= 1 && ipc.tx[i] <= 8 && !ipc.tx[i + 2]) {
                ipc.held |= 1 << (ipc.tx[i] - 1);
            }
        }
        ioc_deliver(NULL);
    }
    if (len > 2 && (ipc.tx[1] == 3 || ipc.tx[1] == 4)) {
        cic_ioc_received(ipc.tx[1], ipc.tx + 2, ipc.tx[0]);
    }
    if (len >= 8 && ipc.tx[1] == 6) {
        ioc_tunnel_rx(ipc.tx + 2, ipc.tx[0]);
    }
    if (len >= 11 && ipc.tx[1] == 2 && ipc.tx[2] == 0x12 && ipc.tx[3] == 1) {
        /* the SH4 asked the IOC to reset it (requestReset): the IOC power-cycles the CPU */
        qemu_log_mask(LOG_UNIMP, "ipc: SH4 requested reset from IOC\n");
        if (!getenv("CIC_NORESET")) {
            qemu_system_reset_request(SHUTDOWN_CAUSE_GUEST_RESET);
        }
    }
    if (len >= 11 && ipc.tx[1] == 2 && ipc.tx[2] == 0x12 && !timer_pending(ipc.t_ch2)) {
        timer_mod(ipc.t_ch2, qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL) + 3 * SCALE_MS);
    }
    timer_mod(ipc.t_txdone, qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL) + 1 * SCALE_MS);
    ipc.txn = 0;
}

static void ipc_cmd(uint32_t v)
{
    if (v & 0x20) { ipc.status &= ~0x20u; }
    if (v & 0x80) { ipc.status &= ~0x80u; }
    if (v & 0x02) { ipc.txn = 0; }
    if (v & 0x10) { ipc_tx_commit(); }
    if (v & 0x01) { ipc.rdpos = 0; }
    if (v & 0x40) {                                  /* frame read: release it */
        if (ipc.rxc > 0) {
            ipc.rxh = (ipc.rxh + 1) % IPC_FRAMES;
            ipc.rxc--;
        }
        ipc.rdpos = 0;
        if (ipc.rxc > 0) {
            ipc.status |= 0x20;
        }
    }
    ipc_irq();
}

static uint32_t ipc_data_read(void)
{
    uint32_t v = 0;
    if (ipc.rxc > 0) {
        IpcFrame *f = &ipc.rx[ipc.rxh];
        for (int i = 0; i < 4; i++) {
            int p = ipc.rdpos + i;
            if (p < f->n) {
                v |= (uint32_t)f->d[p] << (8 * i);
            }
        }
    }
    ipc.rdpos += 4;
    return v;
}

static void ipc_data_write(uint32_t v)
{
    for (int i = 0; i < 4 && ipc.txn < IPC_MAXLEN; i++) {
        ipc.tx[ipc.txn++] = v >> (8 * i);
    }
}

static void ipc_snap(CicSnapIO *io, void *opaque)
{
    int volt = cic_ioc_volt;
    CIC_SNAP(io, ipc.status); CIC_SNAP(io, ipc.mask); CIC_SNAP(io, ipc.rx);
    CIC_SNAP(io, ipc.rxh); CIC_SNAP(io, ipc.rxt); CIC_SNAP(io, ipc.rxc); CIC_SNAP(io, ipc.rdpos);
    CIC_SNAP(io, ipc.tx); CIC_SNAP(io, ipc.txn); CIC_SNAP(io, ipc.ioc_up); CIC_SNAP(io, ipc.held);
    CIC_SNAP(io, ipc.late); CIC_SNAP(io, ipc.late_n); CIC_SNAP(io, ipc.ioc_pending);
    cic_snap_timer(io, ipc.t_txdone); cic_snap_timer(io, ipc.t_ioc);
    cic_snap_timer(io, ipc.t_ch2); cic_snap_timer(io, ipc.t_late); cic_snap_timer(io, ipc.t_waiting);
    CIC_SNAP(io, e2p); CIC_SNAP(io, e2p_wr_count); CIC_SNAP(io, volt);
    cic_ioc_volt = volt;
}

/* cic_e2p arm [directives] | get <addr> <len> | set <addr> <hex> | trace | status */
void hmp_cic_e2p(Monitor *mon, const QDict *qdict)
{
    const char *op = qdict_get_str(qdict, "op"), *arg = qdict_get_try_str(qdict, "arg");
    char *end;
    if (!strcmp(op, "arm")) {              /* also restarts the trace and the counters */
        pstrcpy(e2p_mem_ctl, sizeof(e2p_mem_ctl), arg ? arg : "");
        e2p_wr_count = e2p_injected = 0;
        if (!e2p_trace) {
            e2p_trace = g_string_new(NULL);
        }
        g_string_truncate(e2p_trace, 0);
        monitor_printf(mon, "cic_e2p: OK arm\n");
    } else if (!strcmp(op, "trace")) {
        monitor_puts(mon, e2p_trace ? e2p_trace->str : "");
        monitor_printf(mon, "cic_e2p: OK trace\n");
    } else if (!strcmp(op, "status")) {
        monitor_printf(mon, "cic_e2p: OK writes=%u injected=%u armed=[%s]\n", e2p_wr_count, e2p_injected, e2p_mem_ctl);
    } else if (arg && (!strcmp(op, "get") || !strcmp(op, "set"))) {
        unsigned long a = strtoul(arg, &end, 0), n;
        while (*end == ' ') {
            end++;
        }
        if (op[0] == 'g') {
            n = strtoul(end, NULL, 0);
            if (a >= E2P_SIZE || n > E2P_SIZE - a) {
                monitor_printf(mon, "cic_e2p: ERROR range\n");
                return;
            }
            monitor_printf(mon, "cic_e2p: OK ");
            for (unsigned long i = 0; i < n; i++) {
                monitor_printf(mon, "%02x", e2p[a + i]);
            }
            monitor_printf(mon, "\n");
        } else {
            n = strlen(end) / 2;
            if (a >= E2P_SIZE || n > E2P_SIZE - a || strspn(end, "0123456789abcdefABCDEF") < 2 * n) {
                monitor_printf(mon, "cic_e2p: ERROR range or hex\n");
                return;
            }
            for (unsigned long i = 0; i < n; i++) {
                char h[3] = { end[2 * i], end[2 * i + 1], 0 };
                e2p[a + i] = strtoul(h, NULL, 16);
            }
            monitor_printf(mon, "cic_e2p: OK set %lu\n", n);
        }
    } else {
        monitor_printf(mon, "cic_e2p: ERROR usage: arm [directives] | get <addr> <len> | set <addr> <hex> | trace | status\n");
    }
}

static void ipc_init(CicPciMem *s)
{
    memset(e2p, getenv("CIC_E2P_FILL") ? (int)strtoul(getenv("CIC_E2P_FILL"), NULL, 0) : 0, sizeof(e2p));
    ipc.dev = s;
    ipc.t_txdone = timer_new_ns(QEMU_CLOCK_VIRTUAL, ipc_txdone_tick, NULL);
    ipc.t_ioc = timer_new_ns(QEMU_CLOCK_VIRTUAL, ipc_ioc_tick, NULL);
    ipc.t_ch2 = timer_new_ns(QEMU_CLOCK_VIRTUAL, ipc_ch2_tick, NULL);
    ipc.t_late = timer_new_ns(QEMU_CLOCK_VIRTUAL, ipc_late_tick, NULL);
    ipc.t_waiting = timer_new_ns(QEMU_CLOCK_VIRTUAL, ioc_deliver, NULL);
}

static uint8_t mlb_idx_v;

static uint32_t fpga_special(CicPciMem *s, hwaddr a, bool *hit)
{
    static const uint8_t mlb_ver[4] = { 0x55, 0x01, 0x00, 0x00 };   /* MLB core version: 0x55010000 */
    *hit = true;
    switch (a) {
    case 0x8001c:                                       /* byte index into the MLB core version */
        return mlb_ver[mlb_idx_v & 3];
    case 0x80020 ... 0x8009c:
        return cic_mlb_read((a - 0x80020) / 0x20, (a & 0x1f) / 4);
    case 0x6005c: case 0x60070:                         /* DVD drive: absent */
        return 0;
    case 0x800040 ... 0x80005c: case 0x800078:
        return cic_ata_read((a - 0x800040) / 4);
    /* IPC core (0xB0000): 0xB0034 is an indexed register (dev-ipc writes 0,4,5,6 and reads the byte):
     * 0 = module (0x0A), 4/5/6 = version year/week/revision (requires >= 04 49 2A) */
    case 0xb0010: return ipc_data_read();
    case 0xb0018: return ipc.status;
    case 0xb001c: return ipc.mask;
    case 0xb0034: {
        static const uint8_t ipc_id[8] = { 0x0a, 0, 0, 0, 0x04, 0x49, 0x2a, 0 };
        return ipc_id[s->regs[0xb0034 >> 2] & 7];
    }
    }
    *hit = false;
    return 0;
}

static uint64_t fpga_read(void *o, hwaddr a, unsigned size)
{
    CicPciMem *s = o;
    bool hit;
    uint32_t v = fpga_special(s, a & ~3ULL, &hit);
    if (!hit) {
        v = s->regs[a >> 2];
    }
    qemu_log_mask(LOG_UNIMP, "fpga: R %06x/%u = %08x\n", (unsigned)a, size, v);
    if (size == 4) return v;
    return (v >> ((a & 3) * 8)) & (size == 2 ? 0xffff : 0xff);
}

static void fpga_write(void *o, hwaddr a, uint64_t v, unsigned size)
{
    CicPciMem *s = o;
    qemu_log_mask(LOG_UNIMP, "fpga: W %06x/%u = %08x\n", (unsigned)a, size, (unsigned)v);
    switch (a & ~3ULL) {
    case 0xb0010: ipc_data_write(v); return;
    case 0xb0014: ipc_cmd(v); return;
    case 0xb0018: return;
    case 0x800040 ... 0x80005c: case 0x800078: cic_ata_write((a - 0x800040) / 4, v); return;
    case 0x80020 ... 0x8009c: cic_mlb_write((a - 0x80020) / 0x20, (a & 0x1f) / 4, v); return;
    case 0xb001c: ipc.mask = v; ipc_irq(); return;
    case 0xb0034:
        if (v == 0) {
            ipc_reset();                    /* dev-ipc is (re)initializing: the SH4 rebooted, the IOC restarts the conversation */
        }
        break;
    }
    if ((a & ~3ULL) == 0x8001c) {
        s->regs[a >> 2] = v;
        mlb_idx_v = v & 3;
    }
    if (size == 4) { s->regs[a >> 2] = v; return; }
    uint32_t sh = (a & 3) * 8, m = (size == 2 ? 0xffff : 0xff) << sh;
    s->regs[a >> 2] = (s->regs[a >> 2] & ~m) | ((v << sh) & m);
}

static const MemoryRegionOps fpga_ops = {
    .read = fpga_read, .write = fpga_write, .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 1, .max_access_size = 4 },
};
#define CIC_PCIMEM(o) ((CicPciMem *)(o))

typedef struct { uint16_t vid, did, cls; uint32_t b0, b1; } CicPciInfo;
static const CicPciInfo fpga_info = { 0x10ee, 0x7534, 0x1180, 0x1000000, 0 };
static const CicPciInfo carmine_info = { 0x10cf, 0x202b, 0x0380, 0x1000000, 0x8000000 };

static void fpga_snap(CicSnapIO *io, void *opaque)
{
    CicPciMem *s = opaque;
    cic_snap_sparse(io, s->regs, 0x1000000);
    CIC_SNAP(io, mlb_idx_v);
}

static void pcimem_realize(PCIDevice *d, Error **errp)
{
    CicPciMem *s = CIC_PCIMEM(d);
    s->regs = g_malloc0(0x1000000);
    fpga_init_regs(s->regs);
    ipc_init(s);
    cic_snap_register(ipc_snap, NULL);
    cic_snap_register(fpga_snap, s);
    memory_region_init_io(&s->bar0, OBJECT(d), &fpga_ops, s, "cic-fpga", 0x1000000);
    pci_register_bar(d, 0, PCI_BASE_ADDRESS_SPACE_MEMORY, &s->bar0);
    d->config[PCI_INTERRUPT_PIN] = 1;
}

/* Carmine (Fujitsu MB86297): BAR0 = registers (minimal model, logged), BAR1 = video memory */
static uint64_t carmine_read(void *o, hwaddr a, unsigned size)
{
    CicPciMem *s = o;
    uint32_t v = s->regs[a >> 2];
    if (a - CIC_I2C_BASE < CIC_I2C_SIZE) {
        return cic_i2c_read(a - CIC_I2C_BASE);
    }
    if ((a & ~3ULL) == 0x30000c) {
        v &= ~0xfu;                       /* DDR controller: command bits self-clear on completion */
    }
    if ((a & ~3ULL) == 0x28000) {
        v = 0x3f8000;                     /* command FIFO: bit 14 = full (0), bits 21:15 = free slots (maximum) */
    }
    if (size < 4) {
        v = (v >> ((a & 3) * 8)) & (size == 2 ? 0xffff : 0xff);
    }
    if (current_cpu) {
        qemu_log_mask(LOG_UNIMP, "carmine: R %06x/%u = %08x pc=%08x pr=%08x\n", (unsigned)a, size, v,
                      (unsigned)SUPERH_CPU(current_cpu)->env.pc, (unsigned)SUPERH_CPU(current_cpu)->env.pr);
    } else {
        qemu_log_mask(LOG_UNIMP, "carmine: R %06x/%u = %08x\n", (unsigned)a, size, v);
    }
    return v;
}

/*
 * Command FIFO (0x28400): commands are 32-bit words; for now only "store" (0x34000000, address, value) is
 * interpreted, which the driver uses as a sync marker.
 */
static struct { uint32_t w[4]; int n; } cfifo;

static QEMUTimer *carmine_vsync_timer;

static void carmine_irq_update(CicPciMem *s)
{
    pci_set_irq(PCI_DEVICE(s), (s->regs[0x400000 >> 2] & s->regs[0x400004 >> 2]) != 0);
}

static void carmine_cmd_word(CicPciMem *s, uint32_t w)
{
    cfifo.w[cfifo.n++] = w;
    if ((cfifo.w[0] >> 24) == 0x34 && cfifo.n == 3) {
        uint32_t addr = cfifo.w[1];
        if (s->vram && addr + 4 <= 0x8000000) {
            stl_le_p(s->vram + addr, cfifo.w[2]);
            if (memory_region_is_ram(&s->bar1)) {
                memory_region_set_dirty(&s->bar1, addr, 4);
            }
        }
        s->regs[0x400000 >> 2] |= 0x800;          /* sync done (IRQ 0x800: the driver ISR wakes wait_idle) */
        carmine_irq_update(s);
        cfifo.n = 0;
    } else if ((cfifo.w[0] >> 24) != 0x34 || cfifo.n >= 4) {
        qemu_log_mask(LOG_UNIMP, "carmine: cmd %08x (+%d)\n", cfifo.w[0], cfifo.n - 1);
        cfifo.n = 0;
    }
}

static void carmine_write(void *o, hwaddr a, uint64_t v, unsigned size)
{
    CicPciMem *s = o;
    if (a - CIC_I2C_BASE < CIC_I2C_SIZE) {
        cic_i2c_write(a - CIC_I2C_BASE, v);
        return;
    }
    if (a == 0x28400 && size == 4) {
        carmine_cmd_word(s, v);
    }
    if (a == 0x400000 && size == 4) {                /* interrupt status: write 1 to clear */
        s->regs[a >> 2] &= ~(uint32_t)v;
        carmine_irq_update(s);
        return;
    }
    if (current_cpu) {
        qemu_log_mask(LOG_UNIMP, "carmine: W %06x/%u = %08x pc=%08x pr=%08x\n", (unsigned)a, size, (unsigned)v,
                      (unsigned)SUPERH_CPU(current_cpu)->env.pc, (unsigned)SUPERH_CPU(current_cpu)->env.pr);
    } else {
        qemu_log_mask(LOG_UNIMP, "carmine: W %06x/%u = %08x\n", (unsigned)a, size, (unsigned)v);
    }
    if (size == 4) {
        s->regs[a >> 2] = v;
    } else {
        uint32_t sh = (a & 3) * 8, m = (size == 2 ? 0xffff : 0xff) << sh;
        s->regs[a >> 2] = (s->regs[a >> 2] & ~m) | ((v << sh) & m);
    }
    if (a == 0x400004) {
        carmine_irq_update(s);
    }
}

static const MemoryRegionOps carmine_ops = {
    .read = carmine_read, .write = carmine_write, .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 1, .max_access_size = 4 },
};

/*
 * Video output: composition of the display 0 layers (registers at 0x100000, MB86297 "Carmine" layout): L0 (bottom) ... L5
 * (top) over black. Layer enabled = its bit in DCM1 (0x100) and bit 31 of Ln_EXT_MODE (0x110 + 0x10*n); Ln_MODE_W_H: bits 16..27 = line width in
 * 64-byte units, bits 0..11 = height-1; Ln_ORG_ADR = address in VRAM. 32-bit pixel R<<24|G<<16|B<<8|A with
 * non-premultiplied per-pixel alpha. The composed image is kept in cfb[] (0xffRRGGBB) and goes to the QEMU window and/or
 * IDEmu's frame file (CIC_FRAME=path: 32-byte header 'IDFR', seq, width, height + RGB, the frame.rgb format of the
 * other environments).
 * L1 is the video layer: 16-bit YCbCr (UYVY) from VRAM or, in capture mode, what the capture unit takes from the DSP.
 */
#define CFB_W 1280
#define CFB_H 480
static uint32_t cfb[CFB_W * CFB_H];
static uint32_t cfb_seq;

#define DCM1_L1_ENABLE  (1u << 17)          /* L0 is bit 16, and so on */
#define L1M_16BIT       (1u << 31)
#define L1M_YCBCR       (1u << 30)
#define L1M_CAPTURE     (1u << 29)
#define VCM_ENABLE      (1u << 31)
#define INPUT_DSP       (1u << 12)

typedef struct {
    const uint8_t *pixels;
    unsigned width, height, stride;         /* of the source */
    unsigned x, y, w, h;                    /* on the display */
    uint32_t address;                       /* in VRAM, 0 for the DSP's picture */
    uint32_t number;
} VideoLayer;

static VideoLayer carmine_video_layer(CicPciMem *s)
{
    uint32_t mode = s->regs[0x100030 / 4], place = s->regs[0x100124 / 4], size = s->regs[0x100128 / 4];
    VideoLayer l = { .x = place & 0xfff, .y = (place >> 16) & 0xfff, .w = size & 0xfff, .h = ((size >> 16) & 0xfff) + 1 };

    if (!(s->regs[0x100100 / 4] & DCM1_L1_ENABLE) || !l.w) {
        return (VideoLayer) { 0 };
    }
    if (mode & L1M_CAPTURE) {
        if ((s->regs[0x200000 / 4] & VCM_ENABLE) && (s->regs[0x181ff8 / 4] & INPUT_DSP)) {
            l.pixels = cic_dsp_picture(&l.width, &l.height, &l.number);
            l.stride = l.width * 2;
        }
    } else if ((mode & L1M_16BIT) && (mode & L1M_YCBCR)) {
        l.address = s->regs[0x100034 / 4];
        l.stride = ((mode >> 16) & 0xff) * 64;
        l.width = l.w;
        l.height = l.h;
        if (l.address && l.width * 2 <= l.stride && l.address + (uint64_t)l.stride * l.height <= 0x8000000) {
            l.pixels = s->vram + l.address;
        }
    }
    return l.pixels ? l : (VideoLayer) { 0 };
}

static void carmine_draw_video(const VideoLayer *l)
{
    for (unsigned y = 0; y < l->h && l->y + y < CFB_H; y++) {
        const uint8_t *line = l->pixels + (size_t)(y * l->height / l->h) * l->stride;
        uint32_t *to = cfb + (size_t)(l->y + y) * CFB_W + l->x;

        for (unsigned x = 0; x < l->w && l->x + x < CFB_W; x++) {
            unsigned at = x * l->width / l->w;
            const uint8_t *pair = line + (at & ~1u) * 2;
            int luma = 298 * (pair[1 + (at & 1) * 2] - 16) + 128, cb = pair[0] - 128, cr = pair[2] - 128;
            int r = (luma + 409 * cr) >> 8, g = (luma - 100 * cb - 208 * cr) >> 8, b = (luma + 516 * cb) >> 8;

            to[x] = 0xff000000 | MIN(MAX(r, 0), 255) << 16 | MIN(MAX(g, 0), 255) << 8 | MIN(MAX(b, 0), 255);
        }
    }
}

static void carmine_compose(CicPciMem *s)
{
    static const uint32_t mode_reg[6] = { 0x20, 0x30, 0x40, 0x58, 0x70, 0x88 };
    static const uint32_t org_reg[6] = { 0x24, 0x34, 0x44, 0x5c, 0x74, 0x8c };
    /* recompose only if the layer setup changed or the VRAM of an enabled layer was written (VGA dirty log):
       composition runs under the global lock and, done on every update, slowed the guest down */
    static uint32_t last_cfg[18];
    uint32_t cfg[18];
    bool dirty = false;
    for (int n = 0; n < 6; n++) {
        bool enabled = s->regs[0x100100 / 4] & (1u << (16 + n));
        cfg[n * 3] = enabled ? s->regs[(0x100110 + 0x10 * n) >> 2] : 0;
        cfg[n * 3 + 1] = s->regs[(0x100000 + mode_reg[n]) >> 2];
        cfg[n * 3 + 2] = s->regs[(0x100000 + org_reg[n]) >> 2];
    }
    static VideoLayer last_video;
    VideoLayer video = carmine_video_layer(s);
    if (memcmp(&video, &last_video, sizeof(video)) != 0) {
        last_video = video;
        dirty = true;
    }
    if (memcmp(cfg, last_cfg, sizeof(cfg)) != 0) {
        memcpy(last_cfg, cfg, sizeof(cfg));
        dirty = true;
    }
    if (memory_region_is_ram(&s->bar1)) {
        for (int n = 0; n < 6; n++) {
            uint32_t ls = ((cfg[n * 3 + 1] >> 16) & 0xfff) * 64, b = cfg[n * 3 + 2];
            uint32_t lh2 = MIN((cfg[n * 3 + 1] & 0xfff) + 1, CFB_H);
            if (n != 1 && /* the video layer, below */ (cfg[n * 3] & 0x80000000) && ls && b && b + (uint64_t)ls * lh2 <= 0x8000000) {
                DirtyBitmapSnapshot *snap = memory_region_snapshot_and_clear_dirty(&s->bar1, b, (hwaddr)ls * lh2, DIRTY_MEMORY_VGA);
                if (memory_region_snapshot_get_dirty(&s->bar1, snap, b, (hwaddr)ls * lh2)) {
                    dirty = true;
                }
                g_free(snap);
            }
        }
        if (video.address) {
            hwaddr length = (hwaddr)video.stride * video.height;
            DirtyBitmapSnapshot *snap = memory_region_snapshot_and_clear_dirty(&s->bar1, video.address, length,
                                                                               DIRTY_MEMORY_VGA);
            dirty |= memory_region_snapshot_get_dirty(&s->bar1, snap, video.address, length);
            g_free(snap);
        }
    } else {
        dirty = true;
    }
    if (!dirty) {
        return;
    }
    memset(cfb, 0, sizeof(cfb));
    for (int n = 0; n < 6; n++) {
        uint32_t ext = cfg[n * 3], mode = cfg[n * 3 + 1], base = cfg[n * 3 + 2];
        uint32_t lstride = ((mode >> 16) & 0xfff) * 64;
        int lh = (mode & 0xfff) + 1;
        if (n == 1) {
            if (video.pixels) {
                carmine_draw_video(&video);
            }
            continue;
        }
        if (!(ext & 0x80000000) || !lstride || !base) {
            continue;
        }
        int lw = MIN(CFB_W, (int)(lstride / 4));
        lh = MIN(lh, CFB_H);
        if (base + (uint64_t)lstride * lh > 0x8000000) {
            continue;
        }
        for (int y = 0; y < lh; y++) {
            const uint32_t *src = (const uint32_t *)(s->vram + base + (size_t)y * lstride);
            uint32_t *d = cfb + (size_t)y * CFB_W;
            for (int x = 0; x < lw; x++) {
                uint32_t v = ldl_le_p(src + x);
                /* Layer alpha is unreliable here: libffb's software blend does not write the alpha channel (Carmine's
                   hardware blend does), so some content has alpha 0 and some the partial alpha of the copied images. The
                   correct picture comes from ignoring alpha; only the HMI clear color (transparent white, 0xffffff00) is
                   treated as transparent. */
                if (v == 0xffffff00u) {
                    continue;
                }
                d[x] = 0xff000000 | (v >> 8);
            }
        }
    }
    cfb_seq++;
}

static bool carmine_gfx_update(void *opaque)
{
    CicPciMem *s = opaque;
    static uint32_t shown = ~0u;
    DisplaySurface *ds = qemu_console_surface(s->con);
    if (surface_width(ds) != CFB_W || surface_height(ds) != CFB_H) {
        qemu_console_resize(s->con, CFB_W, CFB_H);
        ds = qemu_console_surface(s->con);
        shown = ~0u;
    }
    carmine_compose(s);
    if (shown == cfb_seq) {
        return true;
    }
    shown = cfb_seq;
    uint8_t *dst = surface_data(ds);
    int stride = surface_stride(ds);
    for (int y = 0; y < CFB_H; y++) {
        memcpy(dst + (size_t)y * stride, cfb + (size_t)y * CFB_W, CFB_W * 4);
    }
    qemu_console_update_full(s->con);
    return true;
}

/* IDEmu frame file (CIC_FRAME): at most ~30 frames/s, only when the image changes */
static QEMUTimer *frame_timer;
static uint8_t *frame_map;
static void carmine_frame_tick(void *o)
{
    CicPciMem *s = o;
    static uint32_t written = ~0u, out_seq;
    carmine_compose(s);
    if (frame_map && written != cfb_seq) {
        written = cfb_seq;
        uint8_t *p = frame_map + 32;
        for (size_t i = 0; i < CFB_W * CFB_H; i++) {
            uint32_t v = cfb[i];
            p[0] = v >> 16; p[1] = v >> 8; p[2] = v;
            p += 3;
        }
        uint32_t hdr[4] = { 0x52464449, ++out_seq, CFB_W, CFB_H };
        smp_wmb();
        memcpy(frame_map, hdr, sizeof(hdr));
    }
    timer_mod(frame_timer, qemu_clock_get_ms(QEMU_CLOCK_REALTIME) + 33);
}

#ifdef _WIN32
/* Windows: the file is mapped with CreateFileMapping/MapViewOfFile and opened with FILE_SHARE_READ|WRITE|DELETE, so that
   IDEmu's Python (mmap ACCESS_READ) can read it and delete the run directory while QEMU keeps it mapped. The view stays
   valid after the handles are closed. */
static uint8_t *cic_win_map_file(const char *path, size_t len)
{
    HANDLE fh, mh;
    void *p;
    LARGE_INTEGER sz;
    fh = CreateFileA(path, GENERIC_READ | GENERIC_WRITE, FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
                     NULL, OPEN_ALWAYS, FILE_ATTRIBUTE_NORMAL, NULL);
    if (fh == INVALID_HANDLE_VALUE) {
        return NULL;
    }
    sz.QuadPart = (LONGLONG)len;
    if (!SetFilePointerEx(fh, sz, NULL, FILE_BEGIN) || !SetEndOfFile(fh)) {
        CloseHandle(fh);
        return NULL;
    }
    mh = CreateFileMappingA(fh, NULL, PAGE_READWRITE, (DWORD)((unsigned long long)len >> 32), (DWORD)(len & 0xffffffffu), NULL);
    if (!mh) {
        CloseHandle(fh);
        return NULL;
    }
    p = MapViewOfFile(mh, FILE_MAP_ALL_ACCESS, 0, 0, len);
    CloseHandle(mh);
    CloseHandle(fh);
    return p;
}
#endif

static void carmine_frame_init(CicPciMem *s)
{
    const char *path = getenv("CIC_FRAME");
    if (!path || !*path) {
        return;
    }
    size_t sz = 32 + (size_t)CFB_W * CFB_H * 3;
#ifdef _WIN32
    frame_map = cic_win_map_file(path, sz);
    if (!frame_map) {
        error_report("cic: could not create %s", path);
        return;
    }
    memset(frame_map, 0, 32);              /* like POSIX O_TRUNC: no frame yet (magic 0) */
#else
    int fd = open(path, O_RDWR | O_CREAT | O_TRUNC, 0644);
    if (fd < 0 || ftruncate(fd, sz) != 0) {
        error_report("cic: could not create %s", path);
        if (fd >= 0) {
            close(fd);
        }
        return;
    }
    frame_map = mmap(NULL, sz, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
    close(fd);
    if (frame_map == MAP_FAILED) {
        frame_map = NULL;
        return;
    }
#endif
    frame_timer = timer_new_ms(QEMU_CLOCK_REALTIME, carmine_frame_tick, s);
    timer_mod(frame_timer, qemu_clock_get_ms(QEMU_CLOCK_REALTIME) + 100);
}

static const GraphicHwOps carmine_gfx_ops = { .gfx_update = carmine_gfx_update };

static void carmine_vsync_tick(void *o)
{
    CicPciMem *s = o;
    s->regs[0x400000 >> 2] |= 0x4;                   /* main display vsync (~60 Hz) */
    s->regs[0x100104 >> 2] &= ~2u;                   /* DCM2: "apply the registers at the next vsync" is done */
    carmine_irq_update(s);
    timer_mod(carmine_vsync_timer, qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL) + NANOSECONDS_PER_SECOND / 60);
}

/* diagnostics: CIC_VRAM_TRACE=1 replaces VRAM with an I/O region that logs the first CPU writes */
static uint64_t vtr_read(void *o, hwaddr a, unsigned size)
{
    CicPciMem *s = o;
    uint64_t v = 0;
    memcpy(&v, s->vram + a, size);
    return v;
}
static void vtr_write(void *o, hwaddr a, uint64_t v, unsigned size)
{
    static int n;
    CicPciMem *s = o;
    memcpy(s->vram + a, &v, size);
    {
        /* CIC_VRAM_TRACE=0xVALUE: log who writes this 32-bit value (up to 4 times per pc/pr pair) */
        static uint32_t want; static int init; static uint32_t seen[512][3];
        if (!init) { const char *e = getenv("CIC_VRAM_TRACE"); want = e ? strtoul(e, NULL, 0) : 0; init = 1; }
        if (want > 1 && size == 4 && (uint32_t)v == want && current_cpu) {
            CPUSH4State *env = &SUPERH_CPU(current_cpu)->env;
            unsigned h = ((env->pc >> 1) ^ (env->pr >> 3)) & 511;
            if (seen[h][0] != env->pc || seen[h][1] != env->pr) { seen[h][0] = env->pc; seen[h][1] = env->pr; seen[h][2] = 0; }
            if (seen[h][2]++ < 4) {
                qemu_log_mask(LOG_UNIMP, "vramval: W %08x = %08x pc=%08x pr=%08x\n", (unsigned)a, (unsigned)v, env->pc, env->pr);
            }
        }
    }
    if (n++ < 400 || (n % 100000) == 0) {
        qemu_log_mask(LOG_UNIMP, "vram: W %08x/%u = %08x pc=%08x (#%d)\n", (unsigned)a, size, (unsigned)v,
                      current_cpu ? (unsigned)SUPERH_CPU(current_cpu)->env.pc : 0, n);
    }
}
static const MemoryRegionOps vtr_ops = { .read = vtr_read, .write = vtr_write, .endianness = DEVICE_LITTLE_ENDIAN,
                                         .valid = { .min_access_size = 1, .max_access_size = 4 } };

static void carmine_snap(CicSnapIO *io, void *opaque)
{
    CicPciMem *s = opaque;
    cic_snap_sparse(io, s->regs, 0x1000000);
    CIC_SNAP(io, cfifo);
    cic_snap_timer(io, carmine_vsync_timer);
}

static void carmine_realize(PCIDevice *d, Error **errp)
{
    /* layer 1's YCbCr matrix out of reset, BT.601 limited range: what carmine_draw_video applies */
    static const uint32_t matrix[6] = { 0x0000012b, 0x01f00198, 0x079c012b, 0x01f0072f, 0x0204012b, 0x01f00000 };
    CicPciMem *s = CIC_PCIMEM(d);
    cic_snap_register(carmine_snap, s);
    cic_i2c_init();
    carmine_vsync_timer = timer_new_ns(QEMU_CLOCK_VIRTUAL, carmine_vsync_tick, s);
    timer_mod(carmine_vsync_timer, qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL) + NANOSECONDS_PER_SECOND / 60);
    s->regs = g_malloc0(0x1000000);
    memcpy(&s->regs[0x1001e0 / 4], matrix, sizeof(matrix));
    /* devg-carmine uses BAR2 = video memory and BAR3 = registers (6 MB mapped) */
    if (getenv("CIC_VRAM_TRACE")) {
        s->vram = g_malloc0(0x8000000);
        memory_region_init_io(&s->bar1, OBJECT(d), &vtr_ops, s, "carmine-vram", 0x8000000);
    } else {
        memory_region_init_ram(&s->bar1, OBJECT(d), "carmine-vram", 0x8000000, errp);
        s->vram = memory_region_get_ram_ptr(&s->bar1);
        memory_region_set_log(&s->bar1, true, DIRTY_MEMORY_VGA);
    }
    s->con = qemu_graphic_console_create(DEVICE(d), 0, &carmine_gfx_ops, s);
    carmine_frame_init(s);
    memory_region_init_io(&s->bar0, OBJECT(d), &carmine_ops, s, "carmine-regs", 0x800000);
    pci_register_bar(d, 2, PCI_BASE_ADDRESS_SPACE_MEMORY, &s->bar1);
    pci_register_bar(d, 3, PCI_BASE_ADDRESS_SPACE_MEMORY, &s->bar0);
    d->config[PCI_INTERRUPT_PIN] = 1;
}

/* system reset (the CPU restarts, IOC/FPGA keep running): IPC state goes back to zero */
static void ipc_reset(void)
{
    if (!ipc.t_txdone) {
        return;
    }
    timer_del(ipc.t_txdone); timer_del(ipc.t_ioc); timer_del(ipc.t_ch2); timer_del(ipc.t_late); timer_del(ipc.t_waiting);
    ipc.status = ipc.mask = 0;
    ipc.rxh = ipc.rxt = ipc.rxc = 0;
    ipc.rdpos = 0; ipc.txn = 0; ipc.late_n = 0;
    ipc.ioc_up = false; ipc.held = 0;
    IpcFrame *f;
    while ((f = ioc_next())) {
        g_free(f);
    }
    if (ipc.dev) {
        pci_set_irq(PCI_DEVICE(ipc.dev), 0);
    }
}

static void fpga_reset(DeviceState *dev)
{
    CicPciMem *s = CIC_PCIMEM(dev);
    if (s->regs) {
        memset(s->regs, 0, 0x1000000);
        fpga_init_regs(s->regs);
    }
    ipc_reset();
}

/* PCI configuration and interrupt line; the rest goes through cic_snap */
static const VMStateDescription vmstate_cic_pcimem = {
    .name = "cic-pcimem", .version_id = 1, .minimum_version_id = 1,
    .fields = (const VMStateField[]) { VMSTATE_PCI_DEVICE(parent_obj, CicPciMem), VMSTATE_END_OF_LIST() }
};

static void fpga_class_init(ObjectClass *oc, const void *data)
{
    PCIDeviceClass *k = PCI_DEVICE_CLASS(oc);
    device_class_set_legacy_reset(DEVICE_CLASS(oc), fpga_reset);
    DEVICE_CLASS(oc)->vmsd = &vmstate_cic_pcimem;
    k->vendor_id = fpga_info.vid; k->device_id = fpga_info.did; k->class_id = 0x1180;
    k->realize = pcimem_realize;
    DEVICE_CLASS(oc)->user_creatable = false;
}

static void carmine_class_init(ObjectClass *oc, const void *data)
{
    PCIDeviceClass *k = PCI_DEVICE_CLASS(oc);
    k->vendor_id = carmine_info.vid; k->device_id = carmine_info.did; k->class_id = 0x0380;
    k->realize = carmine_realize;
    DEVICE_CLASS(oc)->vmsd = &vmstate_cic_pcimem;
    DEVICE_CLASS(oc)->user_creatable = false;
}

static const TypeInfo cic_pci_types[] = {
    { .name = TYPE_CIC_PCIC, .parent = TYPE_PCI_HOST_BRIDGE, .instance_size = sizeof(CicPcic), .class_init = pcic_class_init },
    { .name = "cic-pcic-bridge", .parent = TYPE_PCI_DEVICE, .instance_size = sizeof(PCIDevice), .class_init = bridge_class_init,
      .interfaces = (const InterfaceInfo[]) { { INTERFACE_CONVENTIONAL_PCI_DEVICE }, { } } },
    { .name = "cic-fpga", .parent = TYPE_PCI_DEVICE, .instance_size = sizeof(CicPciMem), .class_init = fpga_class_init,
      .interfaces = (const InterfaceInfo[]) { { INTERFACE_CONVENTIONAL_PCI_DEVICE }, { } } },
    { .name = "cic-carmine", .parent = TYPE_PCI_DEVICE, .instance_size = sizeof(CicPciMem), .class_init = carmine_class_init,
      .interfaces = (const InterfaceInfo[]) { { INTERFACE_CONVENTIONAL_PCI_DEVICE }, { } } },
};
DEFINE_TYPES(cic_pci_types)

/* uPD720101 in slot 2, irq IRL 4 (pci.cfg: setirq -s 2 -i 4): one high speed controller, and two full speed
 * ones that take over its ports when a slower device is plugged (io-usb -dohci pindex=0,pindex=1 -dehci pindex=0). */
static void usb_init(PCIBus *bus)
{
    static const unsigned ports[] = { 3, 2 };
    unsigned first = 0;
    PCIDevice *ehci = pci_new_multifunction(PCI_DEVFN(SLOT_USB, 2), "ich9-usb-ehci1");

    qdev_set_id(DEVICE(ehci), g_strdup("usb"), &error_fatal);
    qdev_prop_set_uint32(DEVICE(ehci), "maxframes", 8);     /* looks for new transfers every 5 ms when idle, not 64 */
    pci_realize_and_unref(ehci, bus, &error_fatal);
    for (int i = 0; i < ARRAY_SIZE(ports); i++) {
        PCIDevice *ohci = pci_new_multifunction(PCI_DEVFN(SLOT_USB, i), "pci-ohci");

        qdev_prop_set_string(DEVICE(ohci), "masterbus", "usb.0");
        qdev_prop_set_uint32(DEVICE(ohci), "firstport", first);
        qdev_prop_set_uint32(DEVICE(ohci), "num-ports", ports[i]);
        pci_realize_and_unref(ohci, bus, &error_fatal);
        first += ports[i];
    }
}

void cic_pci_init(MemoryRegion *sysmem, qemu_irq irq, qemu_irq irq_carmine, qemu_irq irq_usb, qemu_irq irq_dsp)
{
    DeviceState *dev = qdev_new(TYPE_CIC_PCIC);
    SysBusDevice *sb = SYS_BUS_DEVICE(dev);
    PCIBus *bus;
    sysbus_realize_and_unref(sb, &error_fatal);
    cic_map_dual(sysbus_mmio_get_region(sb, 0), 0xfe040000);
    sysbus_connect_irq(sb, 0, irq);
    sysbus_connect_irq(sb, 1, irq_carmine);
    sysbus_connect_irq(sb, 2, irq_usb);
    sysbus_connect_irq(sb, 3, irq_dsp);
    bus = PCI_HOST_BRIDGE(dev)->bus;
    if (!getenv("CIC_NOFPGA")) {
        pci_create_simple(bus, PCI_DEVFN(SLOT_FPGA, 0), "cic-fpga");
    }
    if (!getenv("CIC_NOCARMINE")) {
        pci_create_simple(bus, PCI_DEVFN(SLOT_CARMINE, 0), "cic-carmine");
    }
    pci_create_simple(bus, PCI_DEVFN(SLOT_DSP, 0), "cic-dsp");
    if (!getenv("CIC_NOUSB")) {
        usb_init(bus);
    }
    if (getenv("CIC_NOFPGA")) {
        /* diagnostics */
    }
}
