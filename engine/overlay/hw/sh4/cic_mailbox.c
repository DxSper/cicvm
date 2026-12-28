/*
 * IDEmu CIC: pictures that the DSP writes to the video memory itself, as the DSP firmware of bmw-cic-mmi does for
 * CarPlay (https://github.com/wdijahah/bmw-cic-mmi, cpl/src/cic/rgb_mailbox.h). An SEI unit in the stream names a
 * page of the CIC's memory. Its first half says where the pictures go, its second half which one is done.
 * SPDX-License-Identifier: GPL-2.0-or-later
 */
#include "qemu/osdep.h"
#include "qemu/bswap.h"
#include "qemu/timer.h"
#include "hw/pci/pci_device.h"
#include "hw/sh4/cic_snap.h"
#include "cic.h"

#define UUID "bmw-cic-rgb-mbx1"
#define UUID_SIZE 16
#define SEI_SIZE 45                 /* 06 05 29, UUID, "CPRB:01:" session ":" address, 80 */
#define HOST_MAGIC 0x48525043
#define DSP_MAGIC  0x44525043
#define VERSION 2
#define BUFFERS 3
#define FORMAT_UYVY 0x10
#define FORMAT_KIND 0x7ff           /* without the choice of the colour range */
#define RETRY_NS (2 * SCALE_MS)

enum { H_MAGIC, H_VERSION, H_CONFIG, H_ENABLE, H_FORMAT, H_WIDTH, H_HEIGHT, H_STRIDE, H_BUFFER0, H_BUFFER1, H_SHOWN,
       H_SESSION, H_SENT, H_FLAGS, H_BUFFER2, HOST_WORDS };
enum { D_MAGIC, D_DONE, D_BUFFER, D_SAME, D_PICTURES, D_DROPS, D_STATE, D_ERROR, D_CONVERT_US, D_WRITE_US, D_SESSION,
       D_CONFIG, D_DECODED, D_SKIPPED, D_COLOURS, D_VERSION, DSP_WORDS };
#define DSP_BLOCK 0x40
#define COLOURS(width) (0x80000000 | (width) << 19 | 2 << 8)    /* limited range, matrix not given */

enum { ERROR_NONE, ERROR_HOST_BLOCK, ERROR_FORMAT, ERROR_GEOMETRY };

static struct {
    uint8_t tail[UUID_SIZE + 4];    /* last bytes of the firmware loaded so far */
    bool known;                     /* this firmware has the extension */
    uint32_t address, session, config, done, next, decoded, skipped;
} box;
static bool waiting;                /* a picture is not written yet */
static PCIDevice *dsp;
static QEMUTimer *retry;

void cic_mailbox_reset(void)
{
    memset(&box, 0, sizeof(box));
    waiting = false;
}

void cic_mailbox_firmware(uint32_t word)
{
    memmove(box.tail, box.tail + 4, UUID_SIZE);
    stl_le_p(box.tail + UUID_SIZE, word);
    for (int i = 0; i <= 4 && !box.known; i++) {
        box.known = !memcmp(box.tail + i, UUID, UUID_SIZE);
    }
}

void cic_mailbox_start(void)
{
    box.address = box.session = 0;
    waiting = false;
}

/* A NAL unit of the stream: its size and its first bytes, at least SEI_SIZE of them if it has as many. */
void cic_mailbox_unit(const uint8_t *unit, uint32_t size)
{
    unsigned type = unit[0] & 31, session, address;

    if (!box.known) {
        return;
    }
    if (type == 6 && size == SEI_SIZE && !memcmp(unit + 3, UUID, UUID_SIZE)) {
        g_autofree char *text = g_strndup((const char *)unit + 3 + UUID_SIZE, 25);

        if (sscanf(text, "CPRB:01:%8x:%8x", &session, &address) == 2 && session != box.session) {
            box.session = session;
            box.address = address;
            box.config = box.done = box.next = box.decoded = box.skipped = 0;
        }
    } else if ((type == 1 || type == 5) && size > 1 && (unit[1] & 0x80) && box.address) {
        box.decoded++;
    }
}

static void mailbox_answer(uint32_t error, uint32_t buffer, uint32_t width)
{
    uint32_t block[DSP_WORDS] = {
        [D_MAGIC] = DSP_MAGIC, [D_DONE] = box.done, [D_BUFFER] = buffer, [D_PICTURES] = box.done, [D_ERROR] = error,
        [D_SESSION] = box.session, [D_CONFIG] = box.config, [D_DECODED] = box.decoded, [D_SKIPPED] = box.skipped,
        [D_COLOURS] = width ? COLOURS(width) : 0, [D_VERSION] = VERSION,
    };

    for (int i = 0; i < DSP_WORDS; i++) {
        block[i] = cpu_to_le32(block[i]);
    }
    /* the host reads the rest once "done" has changed */
    pci_dma_write(dsp, box.address + DSP_BLOCK + 4 * D_BUFFER, &block[D_BUFFER], 4 * (DSP_WORDS - D_BUFFER));
    pci_dma_write(dsp, box.address + DSP_BLOCK, block, 4 * D_BUFFER);
}

static void mailbox_write(void *opaque)
{
    uint32_t host[HOST_WORDS], width, height, buffer;
    unsigned picture_width, picture_height;
    uint32_t number;
    const uint8_t *pixels = cic_dsp_picture(&picture_width, &picture_height, &number);

    if (!waiting || !pixels || !box.address) {
        waiting = false;
        return;
    }
    pci_dma_read(dsp, box.address, host, sizeof(host));
    for (int i = 0; i < HOST_WORDS; i++) {
        host[i] = le32_to_cpu(host[i]);
    }
    if (host[H_MAGIC] != HOST_MAGIC || host[H_SESSION] != box.session || !host[H_ENABLE]) {
        waiting = false;
        return;
    }
    if (host[H_CONFIG] != box.config) {
        box.config = host[H_CONFIG];
        box.next = 0;
    }
    if (host[H_VERSION] != VERSION || (host[H_FORMAT] & FORMAT_KIND) != FORMAT_UYVY) {
        waiting = false;
        mailbox_answer(host[H_VERSION] != VERSION ? ERROR_HOST_BLOCK : ERROR_FORMAT, 0, 0);
        return;
    }
    if (box.done - host[H_SHOWN] > 1) {     /* the buffer may still be on the display */
        timer_mod(retry, qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL) + RETRY_NS);
        return;
    }
    waiting = false;
    buffer = host[(const int[BUFFERS]) { H_BUFFER0, H_BUFFER1, H_BUFFER2 }[box.next]];
    width = MIN(host[H_WIDTH], picture_width) & ~1u;
    height = MIN(host[H_HEIGHT], picture_height);
    if (!buffer || !width || !height || host[H_STRIDE] < width * 2) {
        mailbox_answer(ERROR_GEOMETRY, 0, 0);
        return;
    }
    for (uint32_t y = 0; y < height; y++) {
        pci_dma_write(dsp, buffer + y * host[H_STRIDE], pixels + (size_t)y * picture_width * 2, width * 2);
    }
    box.done++;
    mailbox_answer(ERROR_NONE, box.next, width);
    box.next = (box.next + 1) % BUFFERS;
}

/* There is a new picture. */
void cic_mailbox_picture(void)
{
    if (!box.address) {
        return;
    }
    box.skipped += waiting;
    waiting = true;
    mailbox_write(NULL);
}

static void mailbox_snap(CicSnapIO *io, void *opaque)
{
    CIC_SNAP(io, box);
    if (cic_snap_loading(io)) {
        waiting = false;
    }
}

void cic_mailbox_init(PCIDevice *device)
{
    dsp = device;
    retry = timer_new_ns(QEMU_CLOCK_VIRTUAL, mailbox_write, NULL);
    cic_snap_register(mailbox_snap, NULL);
}
