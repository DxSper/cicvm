/*
 * IDEmu CIC: the I2C master of the Carmine and the ADV7180 behind it, which digitizes the analogue video inputs.
 * dev-videoctrl gives up without it, and then nothing connects the video to the display. No input has a signal.
 * SPDX-License-Identifier: GPL-2.0-or-later
 */
#include "qemu/osdep.h"
#include "cic.h"
#include "hw/sh4/cic_snap.h"

enum { STATUS = 0x0, CONTROL = 0x4, CLOCK = 0x8, ADDRESS = 0xc, DATA = 0x10 };
#define STATUS_BUSY     0x80
#define STATUS_REPEATED 0x40
#define STATUS_NO_ACK   0x10
#define STATUS_TRANSMIT 0x08
#define STATUS_FIRST    0x01
#define CONTROL_RESTART 0x20
#define CONTROL_MASTER  0x10
#define CONTROL_DONE    0x01

#define DECODER_ADDRESS 0x40
#define DECODER_BANK    0x0e        /* bit 5: registers of the second bank */
#define DECODER_IDENT   0x11

static struct {
    uint8_t status, control, clock, address, data;
    bool selected, has_index;
    uint8_t index, regs[2][256];
} i2c;

static uint8_t *decoder_register(void)
{
    return &i2c.regs[i2c.index != DECODER_BANK && (i2c.regs[0][DECODER_BANK] & 0x20)][i2c.index];
}

static void i2c_address(void)
{
    bool repeated = i2c.status & STATUS_BUSY, reads = i2c.data & 1;

    i2c.selected = (i2c.data & 0xfe) == DECODER_ADDRESS;
    i2c.has_index = false;
    i2c.status = STATUS_BUSY | STATUS_FIRST | (repeated ? STATUS_REPEATED : 0) |
                 (reads ? 0 : STATUS_TRANSMIT) | (i2c.selected ? 0 : STATUS_NO_ACK);
}

static void i2c_byte(void)
{
    i2c.status &= ~(STATUS_FIRST | STATUS_REPEATED);
    if (!i2c.selected) {
        i2c.data = i2c.status & STATUS_TRANSMIT ? i2c.data : 0xff;
        i2c.status |= STATUS_NO_ACK;
    } else if (!(i2c.status & STATUS_TRANSMIT)) {
        i2c.data = *decoder_register();
        i2c.index++;
    } else if (!i2c.has_index) {
        i2c.index = i2c.data;
        i2c.has_index = true;
    } else {
        if (i2c.index != DECODER_IDENT) {
            *decoder_register() = i2c.data;
        }
        i2c.index++;
    }
}

/* Writing the control register with its "done" bit clear runs the next step, here at once. */
static void i2c_control(uint8_t v)
{
    if (!(v & CONTROL_MASTER)) {
        i2c.status = 0;
        i2c.control = v;
        return;
    }
    if (v & CONTROL_DONE) {
        i2c.control = v;
        return;
    }
    if (!(i2c.status & STATUS_BUSY) || (v & CONTROL_RESTART)) {
        i2c_address();
    } else {
        i2c_byte();
    }
    i2c.control = (v & ~CONTROL_RESTART) | CONTROL_DONE;
}

uint32_t cic_i2c_read(unsigned reg)
{
    switch (reg) {
    case STATUS:
        return i2c.status;
    case CONTROL:
        return i2c.control;
    case CLOCK:
        return i2c.clock;
    case ADDRESS:
        return i2c.address;
    case DATA:
        return i2c.data;
    }
    return 0;
}

void cic_i2c_write(unsigned reg, uint32_t v)
{
    switch (reg) {
    case CONTROL:
        i2c_control(v);
        break;
    case CLOCK:
        i2c.clock = v;
        break;
    case ADDRESS:
        i2c.address = v;
        break;
    case DATA:
        i2c.data = v;
        break;
    }
}

static void i2c_snap(CicSnapIO *io, void *opaque)
{
    CIC_SNAP(io, i2c);
}

void cic_i2c_init(void)
{
    i2c.regs[0][DECODER_IDENT] = 0x1c;
    cic_snap_register(i2c_snap, NULL);
}
