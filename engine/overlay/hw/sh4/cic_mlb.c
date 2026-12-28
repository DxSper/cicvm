/*
 * The MediaLB core of the FPGA, which carries the data of the MOST network. It has four one-way modules,
 * each with a FIFO. No other device is on the ring: what the CIC sends is accepted and dropped, and nothing is received.
 * SPDX-License-Identifier: GPL-2.0-or-later
 */
#include "qemu/osdep.h"
#include "hw/core/irq.h"
#include "system/reset.h"
#include "hw/sh4/cic_snap.h"
#include "cic.h"

enum { DATA, TAG, CHANNEL, CONFIG, DEBUG, MESSAGES, SOURCE, ENABLE };

#define CONTROL_IN 0x01
#define DATA_IN 0x02
#define CONTROL_OUT 0x10
#define DATA_OUT 0x20
#define BUFFERS 2
#define FIFO_WORDS 256
#define MODULE(type) ((uint32_t)(type) << 24 | BUFFERS << 16 | FIFO_WORDS)

static const uint32_t config[] = { MODULE(CONTROL_IN), MODULE(CONTROL_OUT), MODULE(DATA_IN), MODULE(DATA_OUT) };

static struct {
    uint32_t channel, messages, source, enable;
} modules[ARRAY_SIZE(config)];
static qemu_irq irq_line;

static void update_irq(void)
{
    bool level = false;
    for (int i = 0; i < ARRAY_SIZE(modules); i++) {
        level |= modules[i].source & modules[i].enable & 1;
    }
    qemu_set_irq(irq_line, level);
}

uint32_t cic_mlb_read(unsigned module, unsigned reg)
{
    if (module >= ARRAY_SIZE(modules)) {
        return 0;
    }
    switch (reg) {
    case CHANNEL:
        return modules[module].channel;
    case CONFIG:
        return config[module];
    case MESSAGES:
        return modules[module].messages;
    case SOURCE:
        return modules[module].source;
    case ENABLE:
        return modules[module].enable;
    default:
        return 0;
    }
}

void cic_mlb_write(unsigned module, unsigned reg, uint32_t v)
{
    if (module >= ARRAY_SIZE(modules)) {
        return;
    }
    switch (reg) {
    case TAG:                           /* the FIFO holds a part of a message: sent */
        modules[module].messages++;
        modules[module].source |= 1;
        break;
    case CHANNEL:
        modules[module].channel = v;
        break;
    case SOURCE:
        modules[module].source &= ~v;
        break;
    case ENABLE:
        modules[module].enable = v;
        break;
    }
    update_irq();
}

static void mlb_reset(void *opaque)
{
    memset(modules, 0, sizeof(modules));
    update_irq();
}

static void mlb_snap(CicSnapIO *io, void *opaque)
{
    CIC_SNAP(io, modules);
}

void cic_mlb_init(qemu_irq irq)
{
    irq_line = irq;
    cic_snap_register(mlb_snap, NULL);
    qemu_register_reset(mlb_reset, NULL);
}
