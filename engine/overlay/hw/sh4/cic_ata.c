/*
 * Hard disk of the CIC: an ATA device behind the FPGA, answering as device 1 of its second channel.
 *
 * The contents are guest-physical memory at DISK_BASE, out of the CIC's own address map. Snapshots then
 * restore the disk like RAM, "-device loader" fills it and pmemsave reads it. PIO only: the identity
 * announces no DMA, so the driver does not use the FPGA's.
 * SPDX-License-Identifier: GPL-2.0-or-later
 */
#include "qemu/osdep.h"
#include "qemu/bswap.h"
#include "qemu/log.h"
#include "qemu/units.h"
#include "qapi/error.h"
#include "hw/core/irq.h"
#include "system/memory.h"
#include "system/reset.h"
#include "hw/sh4/cic_snap.h"
#include "cic.h"

#define DISK_BASE 0x60000000
#define SECTOR    512
#define MULTIPLE  16
#define HEADS     16
#define TRACK     63

enum { DATA, ERROR_FEATURE, COUNT, LBA_LOW, LBA_MID, LBA_HIGH, DRIVE, STATUS_COMMAND };
enum { ST_ERR = 0x01, ST_DRQ = 0x08, ST_SEEK = 0x10, ST_READY = 0x40, ST_BUSY = 0x80 };
enum { ERR_ABORT = 0x04, ERR_RANGE = 0x10 };
enum { CTL_NIEN = 0x02, CTL_RESET = 0x04, CTL_HOB = 0x80 };
enum { DEV_SELECTED = 0x10, DEV_LBA = 0x40 };

typedef enum { IDLE, READ, WRITE, REPLY } Transfer;

static struct {
    uint16_t reg[8];            /* the last value in the low byte, the one before in the high byte */
    uint8_t status, error, control, multiple, power;
    bool irq;
    uint8_t transfer;
    uint32_t lba, left;         /* sectors still to exchange, the ones in the buffer included */
    uint32_t block;             /* sectors per interrupt */
    uint32_t pos, len;
    uint8_t buffer[MULTIPLE * SECTOR];
} ata;
static MemoryRegion disk;
static uint32_t sectors;
static qemu_irq irq_line;

static void update_irq(void)
{
    qemu_set_irq(irq_line, ata.irq && !(ata.control & CTL_NIEN));
}

static void complete(uint8_t error)
{
    ata.transfer = IDLE;
    ata.error = error;
    ata.status = ST_READY | ST_SEEK | (error ? ST_ERR : 0);
    ata.irq = true;
    update_irq();
}

static void next_block(bool interrupt)
{
    uint32_t n = MIN(ata.left, ata.block);
    ata.pos = 0;
    ata.len = n * SECTOR;
    if (ata.transfer == READ) {
        memcpy(ata.buffer, (uint8_t *)memory_region_get_ram_ptr(&disk) + (uint64_t)ata.lba * SECTOR, ata.len);
    }
    ata.status = ST_READY | ST_SEEK | ST_DRQ;
    ata.irq = interrupt;
    update_irq();
}

static void block_done(void)
{
    uint32_t n = ata.len / SECTOR;
    if (ata.transfer == REPLY) {
        ata.transfer = IDLE;
        ata.status = ST_READY | ST_SEEK;
        return;
    }
    if (ata.transfer == WRITE) {
        uint64_t at = (uint64_t)ata.lba * SECTOR;
        memcpy((uint8_t *)memory_region_get_ram_ptr(&disk) + at, ata.buffer, ata.len);
        memory_region_set_dirty(&disk, at, ata.len);
    }
    ata.lba += n;
    ata.left -= n;
    if (ata.left) {
        next_block(true);
    } else if (ata.transfer == WRITE) {
        complete(0);
    } else {
        ata.transfer = IDLE;
        ata.status = ST_READY | ST_SEEK;
    }
}

static void reply(void)
{
    ata.transfer = REPLY;
    ata.pos = 0;
    ata.len = SECTOR;
    ata.error = 0;
    ata.status = ST_READY | ST_SEEK | ST_DRQ;
    ata.irq = true;
    update_irq();
}

static void put_text(int word, int words, const char *text)
{
    for (int i = 0; i < words * 2; i++) {
        ata.buffer[(word * 2 + i) ^ 1] = *text ? *text++ : ' ';
    }
}

static void identify(void)
{
    uint32_t cylinders = MIN(sectors / (HEADS * TRACK), 16383), chs = cylinders * HEADS * TRACK;
    const struct { uint8_t word; uint16_t value; } words[] = {
        { 0, 0x0040 }, { 1, cylinders }, { 3, HEADS }, { 6, TRACK }, { 47, 0x8000 | MULTIPLE },
        { 49, 0x0a00 },                                 /* LBA, IORDY; no DMA */
        { 53, 0x0003 }, { 54, cylinders }, { 55, HEADS }, { 56, TRACK }, { 57, chs }, { 58, chs >> 16 },
        { 59, 0x0100 | ata.multiple }, { 60, sectors }, { 61, sectors >> 16 },
        { 64, 0x0003 }, { 67, 120 }, { 68, 120 },       /* PIO 3 and 4 */
        { 80, 0x007e },                                 /* up to ATA-6 */
        { 82, 0x0029 }, { 83, 0x5000 }, { 84, 0x4000 }, /* SMART, power management, write cache; flush */
        { 85, 0x0029 }, { 86, 0x1000 }, { 87, 0x4000 },
    };
    memset(ata.buffer, 0, SECTOR);
    for (int i = 0; i < ARRAY_SIZE(words); i++) {
        stw_le_p(ata.buffer + words[i].word * 2, words[i].value);
    }
    put_text(10, 10, "1");
    put_text(23, 4, "1");
    put_text(27, 20, "CICVM DISK");
    reply();
}

/* Attributes: id, flags, value, worst, raw. The CIC checks the temperature and the wear. */
static void smart(void)
{
    static const uint8_t ids[] = { 3, 4, 5, 9, 10, 12, 192, 193, 194, 197 };
    uint8_t sum = 0, sub = ata.reg[ERROR_FEATURE];
    if ((ata.reg[LBA_MID] & 0xff) != 0x4f || (ata.reg[LBA_HIGH] & 0xff) != 0xc2) {
        complete(ERR_ABORT);
        return;
    }
    if (sub != 0xd0 && sub != 0xd1) {
        complete(sub == 0xd2 || sub == 0xd4 || sub == 0xd8 || sub == 0xd9 || sub == 0xda ? 0 : ERR_ABORT);
        return;
    }
    memset(ata.buffer, 0, SECTOR);
    ata.buffer[0] = 16;
    for (int i = 0; i < ARRAY_SIZE(ids); i++) {
        uint8_t *a = ata.buffer + 2 + i * 12;
        a[0] = ids[i];
        if (sub == 0xd0) {
            a[1] = 0x02;
            a[3] = a[4] = 100;
            a[5] = ids[i] == 194 ? 30 : 0;
        }
    }
    for (int i = 0; i < SECTOR - 1; i++) {
        sum += ata.buffer[i];
    }
    ata.buffer[SECTOR - 1] = -sum;
    reply();
}

static void start(Transfer transfer, uint32_t block)
{
    uint8_t dev = ata.reg[DRIVE];
    uint32_t low = ata.reg[LBA_LOW] & 0xff, cylinder = (ata.reg[LBA_MID] & 0xff) | (ata.reg[LBA_HIGH] & 0xff) << 8;
    uint32_t count = ata.reg[COUNT] & 0xff;
    count = count ? count : 256;
    if (dev & DEV_LBA) {
        ata.lba = low | cylinder << 8 | (dev & 0xf) << 24;
    } else {
        ata.lba = (cylinder * HEADS + (dev & 0xf)) * TRACK + low - 1;
    }
    if (!block) {
        complete(ERR_ABORT);
    } else if (ata.lba >= sectors || count > sectors - ata.lba) {
        complete(ERR_RANGE);
    } else {
        ata.error = 0;
        ata.transfer = transfer;
        ata.left = count;
        ata.block = block;
        next_block(transfer == READ);
    }
}

static void command(uint8_t op)
{
    switch (op) {
    case 0xec: identify(); return;
    case 0x20: case 0x21: start(READ, 1); return;
    case 0x30: case 0x31: start(WRITE, 1); return;
    case 0xc4: start(READ, ata.multiple); return;
    case 0xc5: start(WRITE, ata.multiple); return;
    case 0xc6: {
        uint8_t n = ata.reg[COUNT];
        if (n > MULTIPLE || (n & (n - 1))) {     /* 0 turns it off */
            complete(ERR_ABORT);
            return;
        }
        ata.multiple = n;
        break;
    }
    case 0xb0: smart(); return;
    case 0xe5: case 0x98: ata.reg[COUNT] = ata.power; break;
    case 0xe0: case 0xe2: case 0x94: case 0x96: ata.power = 0; break;
    case 0xe1: case 0xe3: case 0x95: case 0x97: ata.power = 0xff; break;
    case 0x10 ... 0x1f: case 0x40: case 0x41: case 0x70: case 0x91: case 0xe6: case 0x99:
    case 0xe7: case 0xef:
        break;
    default:
        qemu_log_mask(LOG_UNIMP, "ata: command %02x\n", op);
        complete(ERR_ABORT);
        return;
    }
    complete(0);
}

static void reset(void)
{
    memset(ata.reg, 0, sizeof(ata.reg));
    ata.reg[COUNT] = ata.reg[LBA_LOW] = ata.error = 1;
    ata.status = ST_READY | ST_SEEK;
    ata.transfer = IDLE;
    ata.power = 0xff;
    ata.irq = false;
    update_irq();
}

/* `reg`: 0-7 for the command block, 14 for the control register. */
uint32_t cic_ata_read(unsigned reg)
{
    bool present = sectors && (ata.reg[DRIVE] & DEV_SELECTED);
    uint32_t v;
    if (!present) {
        return 0;
    }
    switch (reg) {
    case DATA:
        if (ata.pos >= ata.len || (ata.transfer != READ && ata.transfer != REPLY)) {
            return 0;
        }
        v = lduw_le_p(ata.buffer + ata.pos);
        ata.pos += 2;
        if (ata.pos == ata.len) {
            block_done();
        }
        return v;
    case ERROR_FEATURE:
        return ata.error;
    case STATUS_COMMAND:
        ata.irq = false;
        update_irq();
        return ata.status;
    case 14:
        return ata.status;
    default:
        return ata.control & CTL_HOB ? ata.reg[reg] >> 8 : ata.reg[reg] & 0xff;
    }
}

void cic_ata_write(unsigned reg, uint32_t v)
{
    if (reg == 14) {
        if (!(v & CTL_RESET) && (ata.control & CTL_RESET)) {
            reset();
        }
        ata.control = v;
        update_irq();
        return;
    }
    ata.control &= ~CTL_HOB;
    if (reg == DATA) {
        if (ata.transfer == WRITE && ata.pos < ata.len) {
            stw_le_p(ata.buffer + ata.pos, v);
            ata.pos += 2;
            if (ata.pos == ata.len) {
                block_done();
            }
        }
    } else if (reg != STATUS_COMMAND) {
        ata.reg[reg] = ata.reg[reg] << 8 | (v & 0xff);
    } else if (sectors && (ata.reg[DRIVE] & DEV_SELECTED)) {
        ata.irq = false;
        command(v);
    }
}

static void ata_snap(CicSnapIO *io, void *opaque)
{
    CIC_SNAP(io, ata);
}

static void ata_reset(void *opaque)
{
    ata.control = 0;
    ata.multiple = 0;
    reset();
}

void cic_ata_init(MemoryRegion *sysmem, qemu_irq irq)
{
    const char *size = getenv("CIC_DISK_MB");
    uint64_t bytes = size ? strtoull(size, NULL, 10) * MiB : 0;
    irq_line = irq;
    if (bytes) {
        memory_region_init_ram(&disk, NULL, "cic.disk", bytes, &error_fatal);
        memory_region_add_subregion(sysmem, DISK_BASE, &disk);
        sectors = bytes / SECTOR;
    }
    cic_snap_register(ata_snap, NULL);
    qemu_register_reset(ata_reset, NULL);
}
