/*
 * IDEmu CIC: video decoder, a TI DM642 DSP on the PCI bus, and the SH7785 DMA controller its driver copies with.
 *
 * The DSP itself is not emulated: the device answers the CIC's own driver (dspipc-dm642.so) as the firmware
 * would, and passes the H.264 stream sent to it to the character device "video": pieces of NAL units, each
 * after a 32-bit big-endian word with its length and VIDEO_FIRST and VIDEO_LAST. Zero: playback starts or stops.
 * Whoever decodes it sends the pictures back: width and height in 32-bit big-endian words, then the UYVY pixels.
 * SPDX-License-Identifier: GPL-2.0-or-later
 */
#include "qemu/osdep.h"
#include "qemu/bswap.h"
#include "qemu/log.h"
#include "qapi/error.h"
#include "chardev/char-fe.h"
#include "hw/core/irq.h"
#include "hw/pci/pci_device.h"
#include "migration/vmstate.h"
#include "system/address-spaces.h"
#include "system/dma.h"
#include "cic.h"
#include "hw/sh4/cic_snap.h"

/* ---- SH7785 DMA controller: two groups of six channels, copies are instantaneous */

#define DMAC_CHANNELS 12
#define CHCR_DE   0x00000001
#define CHCR_TE   0x00000002
#define CHCR_IE   0x00000004
#define DMAOR_DME 0x0001

static struct {
    uint32_t chan[DMAC_CHANNELS][4];        /* SAR, DAR, TCR, CHCR */
    uint32_t dmaor[2];
} dmac;
static qemu_irq *dmac_irq;

static void dmac_update(int n)
{
    uint32_t chcr = dmac.chan[n][3];
    qemu_set_irq(dmac_irq[n], (chcr & CHCR_TE) && (chcr & CHCR_IE));
}

static unsigned dmac_unit(uint32_t chcr)    /* TS: bytes per transfer */
{
    static const unsigned sizes[] = { 1, 2, 4, 16, 32, 32, 32, 32 };
    return sizes[((chcr >> 3) & 3) | ((chcr >> 18) & 4)];
}

static void dmac_step(uint32_t *address, unsigned mode, unsigned n)     /* fixed, up, down */
{
    *address += mode == 1 ? n : mode == 2 ? -n : 0;
}

static void dmac_run(int n)
{
    uint32_t *c = dmac.chan[n];
    unsigned unit = dmac_unit(c[3]), source = (c[3] >> 12) & 3, target = (c[3] >> 14) & 3;
    uint64_t left = (uint64_t)(c[2] & 0xffffff ? c[2] & 0xffffff : 0x1000000) * unit;
    uint8_t data[4096];

    if ((c[3] & (CHCR_DE | CHCR_TE)) != CHCR_DE || !(dmac.dmaor[n / 6] & DMAOR_DME)) {
        return;
    }
    if (((c[3] >> 8) & 15) != 4) {          /* RS: only memory to memory requests */
        qemu_log_mask(LOG_UNIMP, "dmac%d: request %08x\n", n, c[3]);
        return;
    }
    while (left) {
        unsigned some = source == 1 && target == 1 ? MIN(left, sizeof(data)) : unit;
        address_space_read(&address_space_memory, c[0], MEMTXATTRS_UNSPECIFIED, data, some);
        address_space_write(&address_space_memory, c[1], MEMTXATTRS_UNSPECIFIED, data, some);
        dmac_step(&c[0], source, some);
        dmac_step(&c[1], target, some);
        left -= some;
    }
    c[2] = 0;
    c[3] |= CHCR_TE;
    dmac_update(n);
}

/* 0x20..0x5f channels 0-3, 0x60 DMAOR, 0x70..0x8f channels 4-5 */
static int dmac_channel(int group, hwaddr a)
{
    if (a >= 0x20 && a < 0x60) {
        return group * 6 + (a - 0x20) / 16;
    }
    if (a >= 0x70 && a < 0x90) {
        return group * 6 + 4 + (a - 0x70) / 16;
    }
    return -1;
}

static uint64_t dmac_read(void *opaque, hwaddr a, unsigned size)
{
    int group = (uintptr_t)opaque, n = dmac_channel(group, a);
    return n >= 0 ? dmac.chan[n][(a >> 2) & 3] : a == 0x60 ? dmac.dmaor[group] : 0;
}

static void dmac_write(void *opaque, hwaddr a, uint64_t v, unsigned size)
{
    int group = (uintptr_t)opaque, n = dmac_channel(group, a), reg = (a >> 2) & 3;

    if (a == 0x60) {
        dmac.dmaor[group] = v;
        for (int i = 0; i < 6; i++) {
            dmac_run(group * 6 + i);
        }
    } else if (n >= 0 && reg == 3) {
        dmac.chan[n][3] = v & ~(~dmac.chan[n][3] & CHCR_TE);        /* TE: only cleared by writing 0 */
        dmac_update(n);
        dmac_run(n);
    } else if (n >= 0) {
        dmac.chan[n][reg] = v;
    }
}

static const MemoryRegionOps dmac_ops = {
    .read = dmac_read, .write = dmac_write, .endianness = DEVICE_NATIVE_ENDIAN,
    .valid = { .min_access_size = 2, .max_access_size = 4 },
};

static void dmac_snap(CicSnapIO *io, void *opaque)
{
    CIC_SNAP(io, dmac);
}

void cic_dmac_init(qemu_irq *irq)
{
    static MemoryRegion mr[2];

    dmac_irq = irq;
    for (int i = 0; i < 2; i++) {
        memory_region_init_io(&mr[i], NULL, &dmac_ops, (void *)(uintptr_t)i, "sh7785-dmac", 0x100);
        cic_map_dual(&mr[i], i ? 0xfcc08000 : 0xfc808000);
    }
    cic_snap_register(dmac_snap, NULL);
}

/* ---- DM642 */

#define TYPE_CIC_DSP "cic-dsp"
OBJECT_DECLARE_SIMPLE_TYPE(CicDsp, CIC_DSP)

#define WINDOW_SIZE 0x400000                /* BAR 0: one page of DSP memory, chosen by DSPP */
#define REG_HSR     0x41fff0                /* BAR 1, which starts at DSP address 0x01800000 */
#define REG_HDCR    0x41fff4
#define REG_DSPP    0x41fff8
#define HSR_INTSRC   1                      /* write 1: interrupt seen */
#define HSR_INTAVAL  2
#define HSR_INTAM    4
#define HDCR_WARMRESET 1
#define HDCR_DSPINT    2
#define HDCR_PCIBOOT   4

#define SHARED      0x80000000u             /* what driver and firmware exchange */
#define CONTROL     0x10
#define TO_HOST     0x100
#define TO_DSP      0x2400
#define SHARED_SIZE 0x4700
#define QUEUE_LENGTH 32
#define QUEUE_WRITE  0                      /* free running indexes */
#define QUEUE_READ   0x80
#define QUEUE_ENTRIES 0x100
#define LOADER_MAGIC 0x8a6e4f19
#define FIRMWARE_MAGIC 0xdeadbeef

#define CLASS(m)   ((m)[0] & 0xc0000000)
#define CHANNEL(m) ((m)[0] & 0x3fffffff)
#define INTERNAL   0x40000000u
#define COMMAND    0x80000000u
#define STREAM     0xc0000000u
#define MESSAGE_WORDS 68                    /* channel, id, length, flags, 256 bytes of content */

enum { ADMIN = 1, PLAYER = 0x14, TRACE = 0x15, AV_STREAM = 0x20 };
enum { VERSION = 2, ADD_CHANNELS = 3, DRAIN = 6, DRAINED = 7, HOST_DRAINED = 8 };
enum { START = 0xe1, STOP = 0xe2, EVENT = 0xe7 };
enum { EVENT_PROGRESS = 1, EVENT_STARTED = 4, EVENT_STOPPED = 5 };
enum { RESET, LOADER, RUNNING };

#define PICTURE_HEAD 8
#define PICTURE_SIDE 2048

struct CicDsp {
    PCIDevice parent_obj;
    MemoryRegion window, regs;
    CharFrontend video;
    uint8_t head[PICTURE_HEAD], *incoming;  /* the picture being received */
    uint32_t received, size;
    struct {
        uint32_t phase, hsr, page, message_id;
        uint32_t low[256];                  /* DSP address 0: boot loader mailbox */
        uint32_t shared[SHARED_SIZE / 4];
        bool clock;                         /* the player was told that playback runs */
        /* H.264 stream */
        bool is_video, is_avc;
        uint32_t part, need, have, length_size;
        uint8_t head[1024];
    } s;
};

enum { FORMAT, AVCC, NAL_LENGTH, NAL };     /* parts of the video stream */
#define FORMAT_SIZE 92
#define VIDEO_FIRST 0x80000000u
#define VIDEO_LAST  0x40000000u

static uint32_t *shared(CicDsp *d, uint32_t offset) { return &d->s.shared[offset / 4]; }
static uint32_t *entry(CicDsp *d, uint32_t queue, uint32_t index)
{
    return shared(d, queue + QUEUE_ENTRIES + index % QUEUE_LENGTH * MESSAGE_WORDS * 4);
}

static void dsp_irq(CicDsp *d)
{
    pci_set_irq(PCI_DEVICE(d), (d->s.hsr & HSR_INTAVAL) && !(d->s.hsr & HSR_INTAM));
}

static void dsp_interrupt(CicDsp *d)
{
    d->s.hsr |= HSR_INTSRC | HSR_INTAVAL;
    dsp_irq(d);
}

static unsigned dsp_room(CicDsp *d)
{
    return QUEUE_LENGTH - MIN(*shared(d, TO_HOST + QUEUE_WRITE) - *shared(d, TO_HOST + QUEUE_READ), QUEUE_LENGTH);
}

static void dsp_send(CicDsp *d, uint32_t channel, uint32_t id, uint32_t flags, const void *content, uint32_t length)
{
    uint32_t *write = shared(d, TO_HOST + QUEUE_WRITE), *m = entry(d, TO_HOST, *write);

    memset(m, 0, MESSAGE_WORDS * 4);
    m[0] = channel;
    m[1] = id;
    m[2] = length;
    m[3] = flags;
    memcpy(&m[4], content, length);
    ++*write;
    dsp_interrupt(d);
}

/* Messages of the player: header, content, sum of the words before it. */
static void player_send(CicDsp *d, uint32_t channel, uint32_t what, const void *content, uint32_t length)
{
    uint32_t m[MESSAGE_WORDS - 4] = { 0xffff0000, 0xad | what << 16, 2 | length << 16 };
    uint32_t words = 3 + DIV_ROUND_UP(length, 4);

    memcpy(&m[3], content, length);
    for (int i = 0; i < words; i++) {
        m[words] += m[i];
    }
    dsp_send(d, COMMAND | channel, ++d->s.message_id, 0, m, (words + 1) * 4);
}

static void player_event(CicDsp *d, uint32_t type, uint32_t position)
{
    uint32_t event[] = { type, 0, position };
    player_send(d, PLAYER, EVENT, event, sizeof(event));
}

static void dsp_admin(CicDsp *d, const uint32_t *m)
{
    static const uint32_t version[] = { VERSION, 3, 0, 0 };
    static const uint32_t channels[] = {
        ADD_CHANNELS, 3, PLAYER, COMMAND, 0, TRACE, COMMAND, 0, AV_STREAM, STREAM, 0,
    };

    switch (m[4]) {
    case VERSION:
        dsp_send(d, INTERNAL | ADMIN, m[1], 0, version, sizeof(version));
        dsp_send(d, INTERNAL | ADMIN, ++d->s.message_id, 0, channels, sizeof(channels));
        break;
    case DRAIN: {
        uint32_t drained[] = { DRAINED, m[5] };
        dsp_send(d, INTERNAL | ADMIN, m[1], 0, drained, sizeof(drained));
        break;
    }
    case HOST_DRAINED:
        break;
    default:
        qemu_log_mask(LOG_UNIMP, "dsp: admin message %u\n", m[4]);
    }
}

static void video_out(CicDsp *d, const void *data, uint32_t length, uint32_t place)
{
    uint8_t head[4];

    stl_be_p(head, length | place);
    qemu_chr_fe_write_all(&d->video, head, sizeof(head));
    qemu_chr_fe_write_all(&d->video, data, length);
}

/* ---- decoded pictures, not part of the snapshots */

static struct {
    uint8_t *pixels;
    unsigned width, height;
    uint32_t number;
    bool playing;
} picture;

const uint8_t *cic_dsp_picture(unsigned *width, unsigned *height, uint32_t *number)
{
    *width = picture.width;
    *height = picture.height;
    *number = picture.number;
    return picture.pixels;
}

static void picture_set(uint8_t *pixels, unsigned width, unsigned height)
{
    g_free(picture.pixels);
    picture.pixels = pixels;
    picture.width = width;
    picture.height = height;
    picture.number++;
}

static int picture_room(void *opaque)
{
    return 0x10000;
}

static void picture_receive(void *opaque, const uint8_t *data, int length)
{
    CicDsp *d = opaque;

    while (length) {
        uint32_t some;

        if (d->received < PICTURE_HEAD) {
            some = MIN(length, PICTURE_HEAD - d->received);
            memcpy(d->head + d->received, data, some);
        } else {
            some = MIN(length, PICTURE_HEAD + d->size - d->received);
            if (d->incoming) {
                memcpy(d->incoming + d->received - PICTURE_HEAD, data, some);
            }
        }
        d->received += some;
        data += some;
        length -= some;
        if (d->received == PICTURE_HEAD) {
            uint32_t width = ldl_be_p(d->head), height = ldl_be_p(d->head + 4);
            bool valid = width && height && width <= PICTURE_SIDE && height <= PICTURE_SIDE && !(width & 1);

            d->size = valid ? width * height * 2 : 0;
            d->incoming = valid ? g_malloc(d->size) : NULL;
        }
        if (d->received >= PICTURE_HEAD && d->received == PICTURE_HEAD + d->size) {
            if (d->incoming && picture.playing) {
                picture_set(d->incoming, ldl_be_p(d->head), ldl_be_p(d->head + 4));
                cic_mailbox_picture();
            } else {
                g_free(d->incoming);
            }
            d->incoming = NULL;
            d->received = d->size = 0;
        }
    }
}

static void picture_event(void *opaque, QEMUChrEvent event)
{
    CicDsp *d = opaque;

    if (event == CHR_EVENT_OPENED || event == CHR_EVENT_CLOSED) {
        g_clear_pointer(&d->incoming, g_free);
        d->received = d->size = 0;
    }
}

static void picture_play(bool playing)
{
    picture.playing = playing;
    picture_set(NULL, 0, 0);
}

static void dsp_command(CicDsp *d, const uint32_t *m)
{
    uint32_t what = m[5] >> 16;

    qemu_log_mask(LOG_UNIMP, "dsp: command %02x, %u bytes: %08x\n", what, m[6] >> 16, m[7]);
    if (what == START) {
        d->s.clock = false;
        d->s.part = FORMAT;
        d->s.need = d->s.have = 0;
        d->s.is_video = d->s.is_avc = false;
        picture_play(true);
        cic_mailbox_start();
        video_out(d, NULL, 0, 0);
        player_event(d, EVENT_STARTED, 0);
    } else if (what == STOP) {
        picture_play(false);
        video_out(d, NULL, 0, 0);
        player_event(d, EVENT_STOPPED, 0);
    }
}

/* avcC box: the sequence and picture parameters */
static void video_parameters(CicDsp *d)
{
    const uint8_t *p = d->s.head + 5, *end = d->s.head + d->s.have;

    d->s.length_size = (d->s.head[4] & 3) + 1;
    for (int set = 0; set < 2 && p < end; set++) {
        for (int n = *p++ & (set ? 0xff : 0x1f); n > 0 && p + 2 <= end; n--) {
            unsigned length = MIN(lduw_be_p(p), end - p - 2);
            video_out(d, p + 2, length, VIDEO_FIRST | VIDEO_LAST);
            p += 2 + length;
        }
    }
}

static void video_next(CicDsp *d, uint32_t part, uint32_t need)
{
    d->s.part = part;
    d->s.need = need;
    d->s.have = 0;
}

static void video_in(CicDsp *d, const uint8_t *data, uint32_t length)
{
    while (length) {
        uint32_t some = MIN(length, d->s.need - d->s.have);

        if (d->s.part == NAL) {
            video_out(d, data, some, (d->s.have ? 0 : VIDEO_FIRST) |
                                     (d->s.have + some == d->s.need ? VIDEO_LAST : 0));
        }
        if (d->s.have < sizeof(d->s.head)) {            /* all of it, but for the NAL units */
            memcpy(d->s.head + d->s.have, data, MIN(some, sizeof(d->s.head) - d->s.have));
        }
        d->s.have += some;
        data += some;
        length -= some;
        if (d->s.have < d->s.need) {
            return;
        }
        switch (d->s.part) {
        case FORMAT: {
            uint32_t size = ldl_le_p(d->s.head + 0x54);
            if (size < 7 || size > sizeof(d->s.head)) {
                qemu_log_mask(LOG_GUEST_ERROR, "dsp: %u bytes of video parameters\n", size);
                d->s.is_avc = false;
                return;
            }
            video_next(d, AVCC, size);
            break;
        }
        case AVCC:
            video_parameters(d);
            video_next(d, NAL_LENGTH, d->s.length_size);
            break;
        case NAL_LENGTH: {
            uint32_t size = 0;
            for (int i = 0; i < d->s.length_size; i++) {
                size = size << 8 | d->s.head[i];
            }
            if (size) {
                video_next(d, NAL, size);
            } else {
                d->s.have = 0;
            }
            break;
        }
        case NAL:
            cic_mailbox_unit(d->s.head, d->s.need);
            video_next(d, NAL_LENGTH, d->s.length_size);
            break;
        }
    }
}

/* A stream packet: data ("MPEG", length, bytes) and a table of properties and pieces of that data. */
static void dsp_packet(CicDsp *d, uint32_t data_at, uint32_t data_size, uint32_t table_at, uint32_t table_size)
{
    g_autofree uint8_t *data = NULL;
    uint32_t table[0x100], position = 0;

    if (data_size > 0x100000 || data_size < 8 || table_size > sizeof(table) || table_size < 0x24) {
        qemu_log_mask(LOG_UNIMP, "dsp: packet of %u and %u bytes\n", data_size, table_size);
        return;
    }
    data = g_malloc(data_size);
    pci_dma_read(PCI_DEVICE(d), data_at, data, data_size);
    pci_dma_read(PCI_DEVICE(d), table_at, table, table_size);
    for (uint32_t i = 0; i < table[4] && 0x24 + 8 * i + 8 <= table_size; i++) {
        uint32_t value = table[9 + 2 * i], key = table[10 + 2 * i];

        if (!(key & 0x80000000)) {
            if (d->s.is_video && d->s.is_avc && key <= data_size - 8 && value <= data_size - 8 - key) {
                video_in(d, data + 8 + value, key);
            }
        } else if (key == 0xf9000003 || key == 0xf9000004) {        /* video or audio follows */
            d->s.is_video = key == 0xf9000003;
        } else if (key == 0xf9000021 && d->s.is_video) {            /* codec */
            d->s.is_avc = value == 0x41564331;
            video_next(d, FORMAT, FORMAT_SIZE);
        } else if (key == 0x8e000000 && d->s.is_video) {            /* time in microseconds */
            position = value;
        }
    }
    if (d->s.is_avc && !d->s.clock) {
        static const char text[] = "\0\0\0\0AVPipeReady StartRefClk";
        d->s.clock = true;
        player_send(d, TRACE, EVENT, text, sizeof(text));
    }
    if (position) {
        player_event(d, EVENT_PROGRESS, (uint64_t)position * 45 / 1000);
    }
}

static void dsp_stream(CicDsp *d, const uint32_t *m)
{
    uint32_t returned[28];

    if (m[4] == 2 && m[6] == 2) {
        dsp_packet(d, m[8], m[10], m[11], m[13]);
    } else {
        qemu_log_mask(LOG_UNIMP, "dsp: stream message %u, %u ranges\n", m[4], m[6]);
    }
    memcpy(returned, &m[4], sizeof(returned));
    returned[0] = 3;                        /* the driver gets its buffer back */
    dsp_send(d, STREAM | CHANNEL(m), m[1], 1, returned, sizeof(returned));
}

static void dsp_receive(CicDsp *d)
{
    uint32_t *read = shared(d, TO_DSP + QUEUE_READ), *write = shared(d, TO_DSP + QUEUE_WRITE);

    while (*write - *read - 1 < QUEUE_LENGTH && dsp_room(d) >= 4) {
        uint32_t m[MESSAGE_WORDS];

        memcpy(m, entry(d, TO_DSP, *read), sizeof(m));
        ++*read;
        if (m[0] == (INTERNAL | ADMIN)) {
            dsp_admin(d, m);
        } else if (m[0] == (COMMAND | PLAYER)) {
            dsp_command(d, m);
        } else if (CLASS(m) == STREAM) {
            dsp_stream(d, m);
        } else {
            qemu_log_mask(LOG_UNIMP, "dsp: message for channel %08x\n", m[0]);
        }
    }
}

static void dsp_firmware_start(CicDsp *d)
{
    memset(d->s.shared, 0, sizeof(d->s.shared));
    *shared(d, CONTROL) = SHARED + TO_HOST;
    *shared(d, CONTROL + 4) = SHARED + TO_DSP;
    *shared(d, 0) = SHARED + CONTROL;
    *shared(d, 4) = FIRMWARE_MAGIC;
    d->s.phase = RUNNING;
}

static void dsp_reset(DeviceState *dev)
{
    CicDsp *d = CIC_DSP(dev);

    memset(&d->s, 0, sizeof(d->s));
    picture_play(false);
    cic_mailbox_reset();
    dsp_irq(d);
}

/* The parts of DSP memory that matter; the firmware itself is not kept. */
static uint32_t *dsp_memory(CicDsp *d, hwaddr a)
{
    uint32_t address = d->s.page * WINDOW_SIZE + a;

    if (address < sizeof(d->s.low)) {
        return &d->s.low[address / 4];
    }
    return address - SHARED < SHARED_SIZE ? shared(d, address - SHARED) : NULL;
}

static uint64_t window_read(void *opaque, hwaddr a, unsigned size)
{
    uint32_t *word = dsp_memory(opaque, a);
    return word ? *word : 0;
}

static void window_write(void *opaque, hwaddr a, uint64_t v, unsigned size)
{
    CicDsp *d = opaque;
    uint32_t *word = dsp_memory(d, a);

    if (d->s.phase == LOADER) {
        cic_mailbox_firmware(v);
    }
    if (!word) {
        return;
    }
    *word = v;
    if (d->s.phase == LOADER && word == &d->s.low[2] && v) {        /* entry point */
        dsp_firmware_start(d);
    } else if (d->s.phase == RUNNING && word == shared(d, TO_HOST + QUEUE_READ)) {
        dsp_receive(d);
    }
}

static const MemoryRegionOps window_ops = {
    .read = window_read, .write = window_write, .endianness = DEVICE_LITTLE_ENDIAN,
    .impl = { .min_access_size = 4, .max_access_size = 4 },
};

static uint64_t regs_read(void *opaque, hwaddr a, unsigned size)
{
    CicDsp *d = opaque;

    switch (a) {
    case REG_HSR:
        return d->s.hsr;
    case REG_HDCR:
        return HDCR_PCIBOOT;
    case REG_DSPP:
        return d->s.page;
    }
    qemu_log_mask(LOG_UNIMP, "dsp: R %06x\n", (unsigned)a);
    return 0;
}

static void regs_write(void *opaque, hwaddr a, uint64_t v, unsigned size)
{
    CicDsp *d = opaque;

    switch (a) {
    case REG_HSR:
        d->s.hsr = (d->s.hsr & ~HSR_INTAM) | (v & HSR_INTAM);
        if (v & HSR_INTSRC) {
            d->s.hsr &= ~(HSR_INTSRC | HSR_INTAVAL);
        }
        dsp_irq(d);
        break;
    case REG_HDCR:
        if (v & HDCR_WARMRESET) {
            uint32_t page = d->s.page;
            dsp_reset(DEVICE(d));
            d->s.page = page;
        } else if ((v & HDCR_DSPINT) && d->s.phase == RESET) {      /* starts the boot loader */
            static const uint32_t loader[] = {
                0, LOADER_MAGIC,            /* entry point, set by the host to start the firmware */
                0x400, 0x3ffff, 0x80000000, 0x81ffffff,     /* where it may load: internal memory, SDRAM */
            };
            memset(d->s.low, 0, sizeof(d->s.low));
            memcpy(&d->s.low[2], loader, sizeof(loader));
            d->s.phase = LOADER;
            dsp_interrupt(d);
        } else if ((v & HDCR_DSPINT) && d->s.phase == RUNNING) {
            dsp_receive(d);
        }
        break;
    case REG_DSPP:
        d->s.page = v & 0x3ff;
        break;
    default:
        qemu_log_mask(LOG_UNIMP, "dsp: W %06x = %08x\n", (unsigned)a, (unsigned)v);
    }
}

static const MemoryRegionOps regs_ops = {
    .read = regs_read, .write = regs_write, .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 4, .max_access_size = 4 },
};

static void dsp_snap(CicSnapIO *io, void *opaque)
{
    CicDsp *d = opaque;
    CIC_SNAP(io, d->s);
    CIC_SNAP(io, picture.playing);
    if (cic_snap_loading(io)) {
        picture_set(NULL, 0, 0);
    }
}

static void dsp_realize(PCIDevice *pci, Error **errp)
{
    CicDsp *d = CIC_DSP(pci);
    Chardev *video = qemu_chr_find("video");

    if (video && !qemu_chr_fe_init(&d->video, video, errp)) {
        return;
    }
    if (video) {
        qemu_chr_fe_set_handlers(&d->video, picture_room, picture_receive, picture_event, NULL, d, NULL, true);
    }
    memory_region_init_io(&d->window, OBJECT(d), &window_ops, d, "dsp-memory", WINDOW_SIZE);
    memory_region_init_io(&d->regs, OBJECT(d), &regs_ops, d, "dsp-regs", 0x800000);
    pci_register_bar(pci, 0, PCI_BASE_ADDRESS_MEM_PREFETCH, &d->window);
    pci_register_bar(pci, 1, PCI_BASE_ADDRESS_SPACE_MEMORY, &d->regs);
    pci->config[PCI_INTERRUPT_PIN] = 1;
    cic_mailbox_init(pci);
    cic_snap_register(dsp_snap, d);
}

static const VMStateDescription vmstate_dsp = {
    .name = TYPE_CIC_DSP, .version_id = 1, .minimum_version_id = 1,
    .fields = (const VMStateField[]) { VMSTATE_PCI_DEVICE(parent_obj, CicDsp), VMSTATE_END_OF_LIST() }
};

static void dsp_class_init(ObjectClass *oc, const void *data)
{
    DeviceClass *dc = DEVICE_CLASS(oc);
    PCIDeviceClass *k = PCI_DEVICE_CLASS(oc);

    k->vendor_id = PCI_VENDOR_ID_TI;
    k->device_id = 0x9065;
    k->subsystem_vendor_id = 0x1652;        /* checked by the driver */
    k->subsystem_id = 0x0642;
    k->class_id = PCI_CLASS_MULTIMEDIA_VIDEO;
    k->realize = dsp_realize;
    device_class_set_legacy_reset(dc, dsp_reset);
    dc->vmsd = &vmstate_dsp;
    dc->user_creatable = false;
}

static const TypeInfo dsp_types[] = {
    { .name = TYPE_CIC_DSP, .parent = TYPE_PCI_DEVICE, .instance_size = sizeof(CicDsp), .class_init = dsp_class_init,
      .interfaces = (const InterfaceInfo[]) { { INTERFACE_CONVENTIONAL_PCI_DEVICE }, { } } },
};
DEFINE_TYPES(dsp_types)
