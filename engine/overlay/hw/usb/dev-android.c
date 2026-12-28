/*
 * Android phone that supports the Android Open Accessory protocol.
 *
 * The host reads the protocol version, sends its identity and asks for the accessory mode. The phone then
 * leaves the bus and comes back as an accessory, whose two bulk endpoints are the two directions of a
 * character device: whatever is behind it plays the application of the phone.
 * SPDX-License-Identifier: GPL-2.0-or-later
 */
#include "qemu/osdep.h"
#include "qemu/fifo8.h"
#include "qemu/log.h"
#include "qemu/module.h"
#include "qemu/timer.h"
#include "chardev/char-fe.h"
#include "hw/core/qdev-properties.h"
#include "hw/core/qdev-properties-system.h"
#include "hw/usb/usb.h"
#include "migration/vmstate.h"
#include "qapi/error.h"
#include "qom/object.h"
#include "desc.h"

#define TYPE_USB_ANDROID "usb-android"
OBJECT_DECLARE_SIMPLE_TYPE(AndroidState, USB_ANDROID)

#define BUFFER      (64 * 1024)
#define ABSENCE_MS  500         /* between the two modes */
#define PROTOCOL    2

enum { EP_IN = 1, EP_OUT };
enum { GET_PROTOCOL = 51, SEND_STRING, START };     /* vendor requests */

struct AndroidState {
    USBDevice dev;
    USBEndpoint *in;
    CharFrontend chr;
    Fifo8 to_host, to_app;
    QEMUTimer *change;
    guint watch;
    bool accessory;
    bool ended;                 /* the last transfer to the host needs an empty packet to end */
};

enum { STR_MANUFACTURER = 1, STR_PRODUCT, STR_SERIAL };

static const USBDescStrings strings = {
    [STR_MANUFACTURER] = "Google",
    [STR_PRODUCT]      = "Android",
    [STR_SERIAL]       = "1",
};

#define DEVICE_AT(packet) &(const USBDescDevice) { \
    .bcdUSB = 0x0200, .bMaxPacketSize0 = 64, .bNumConfigurations = 1, \
    .confs = (USBDescConfig[]) { { \
        .bNumInterfaces = 1, .bConfigurationValue = 1, .bmAttributes = USB_CFG_ATT_ONE, .bMaxPower = 250, \
        .nif = 1, .ifs = &(const USBDescIface) { \
            .bNumEndpoints = 2, .bInterfaceClass = USB_CLASS_VENDOR_SPEC, .bInterfaceSubClass = 0xff, \
            .eps = (USBDescEndpoint[]) { \
                { .bEndpointAddress = USB_DIR_IN | EP_IN, .bmAttributes = USB_ENDPOINT_XFER_BULK, \
                  .wMaxPacketSize = packet }, \
                { .bEndpointAddress = USB_DIR_OUT | EP_OUT, .bmAttributes = USB_ENDPOINT_XFER_BULK, \
                  .wMaxPacketSize = packet }, \
            }, \
        }, \
    } }, \
}

#define DESCRIPTOR(product) { \
    .id = { .idVendor = 0x18d1, .idProduct = product, .bcdDevice = 1, .iManufacturer = STR_MANUFACTURER, \
            .iProduct = STR_PRODUCT, .iSerialNumber = STR_SERIAL }, \
    .full = DEVICE_AT(64), .high = DEVICE_AT(512), .str = strings }

static const USBDesc phone = DESCRIPTOR(0x4ee1), accessory = DESCRIPTOR(0x2d00);

static void android_drop(AndroidState *s)
{
    fifo8_reset(&s->to_host);
    fifo8_reset(&s->to_app);
    s->ended = false;
}

static void android_change_mode(void *opaque)
{
    AndroidState *s = opaque;
    USBDevice *dev = &s->dev;
    Error *err = NULL;

    if (dev->attached) {
        usb_device_detach(dev);
        qemu_chr_fe_disconnect(&s->chr);        /* one connection for each time the accessory mode starts */
        timer_mod(s->change, qemu_clock_get_ms(QEMU_CLOCK_VIRTUAL) + ABSENCE_MS);
        return;
    }
    android_drop(s);
    s->accessory = true;
    dev->usb_desc = &accessory;
    usb_desc_init(dev);
    usb_device_attach(dev, &err);
    if (err) {
        error_report_err(err);
    }
    qemu_chr_fe_accept_input(&s->chr);
}

static gboolean android_send(void *unused, GIOCondition condition, void *opaque)
{
    AndroidState *s = opaque;

    s->watch = 0;
    while (!fifo8_is_empty(&s->to_app)) {
        uint32_t size;
        const uint8_t *data = fifo8_peek_bufptr(&s->to_app, fifo8_num_used(&s->to_app), &size);
        int sent = qemu_chr_fe_write(&s->chr, data, size);

        if (sent <= 0) {
            if (qemu_chr_fe_backend_open(&s->chr)) {
                s->watch = qemu_chr_fe_add_watch(&s->chr, G_IO_OUT | G_IO_HUP, android_send, s);
            }
            break;
        }
        fifo8_drop(&s->to_app, sent);
    }
    return G_SOURCE_REMOVE;
}

static int android_room(void *opaque)
{
    AndroidState *s = opaque;
    return s->accessory && s->dev.configuration ? fifo8_num_free(&s->to_host) : 0;
}

static void android_receive(void *opaque, const uint8_t *data, int size)
{
    AndroidState *s = opaque;
    fifo8_push_all(&s->to_host, data, size);
    s->ended = false;
    usb_wakeup(s->in, 0);
}

static void android_event(void *opaque, QEMUChrEvent event)
{
    AndroidState *s = opaque;

    if (event == CHR_EVENT_CLOSED) {
        fifo8_reset(&s->to_app);        /* the host can still read what was sent to it */
    }
}

static void android_reset(USBDevice *dev)
{
    android_drop(USB_ANDROID(dev));
}

static void android_control(USBDevice *dev, USBPacket *p, int request, int value, int index, int length, uint8_t *data)
{
    AndroidState *s = USB_ANDROID(dev);

    if (usb_desc_handle_control(dev, p, request, value, index, length, data) >= 0) {
        if (request == (DeviceOutRequest | USB_REQ_SET_CONFIGURATION)) {
            qemu_chr_fe_accept_input(&s->chr);
        }
        return;
    }
    switch (request) {
    case (USB_DIR_IN | USB_TYPE_VENDOR | USB_RECIP_DEVICE) << 8 | GET_PROTOCOL:
        if (length >= 2) {
            stw_le_p(data, PROTOCOL);
            p->actual_length = 2;
            return;
        }
        break;
    case (USB_DIR_OUT | USB_TYPE_VENDOR | USB_RECIP_DEVICE) << 8 | SEND_STRING:
        return;
    case (USB_DIR_OUT | USB_TYPE_VENDOR | USB_RECIP_DEVICE) << 8 | START:
        timer_mod(s->change, qemu_clock_get_ms(QEMU_CLOCK_VIRTUAL) + 10);   /* once this request is answered */
        return;
    }
    qemu_log_mask(LOG_UNIMP, "usb-android: request %04x value %04x index %04x length %d\n",
                  request, value, index, length);
    p->status = USB_RET_STALL;
}

static void android_data(USBDevice *dev, USBPacket *p)
{
    AndroidState *s = USB_ANDROID(dev);
    size_t size = p->iov.size;

    if (!s->accessory) {
        p->status = USB_RET_NAK;
    } else if (p->pid == USB_TOKEN_IN && p->ep->nr == EP_IN) {
        bool more = !fifo8_is_empty(&s->to_host);

        if (!more && !s->ended) {
            p->status = USB_RET_NAK;
            return;
        }
        s->ended = false;
        size = MIN(size, fifo8_num_used(&s->to_host));
        for (size_t left = size; left;) {
            uint32_t n;
            const uint8_t *part = fifo8_pop_bufptr(&s->to_host, left, &n);
            usb_packet_copy(p, (void *)part, n);
            left -= n;
        }
        if (more) {
            s->ended = size % p->ep->max_packet_size == 0 && fifo8_is_empty(&s->to_host);
            qemu_chr_fe_accept_input(&s->chr);
        }
    } else if (p->pid == USB_TOKEN_OUT && p->ep->nr == EP_OUT) {
        uint8_t part[512];

        if (!qemu_chr_fe_backend_open(&s->chr) || fifo8_num_free(&s->to_app) < size) {
            p->status = USB_RET_NAK;        /* the application is not reading */
            return;
        }
        for (size_t left = size; left;) {
            size_t n = MIN(left, sizeof(part));
            usb_packet_copy(p, part, n);
            fifo8_push_all(&s->to_app, part, n);
            left -= n;
        }
        if (!s->watch) {
            android_send(NULL, 0, s);
        }
    } else {
        p->status = USB_RET_STALL;
    }
}

static void android_realize(USBDevice *dev, Error **errp)
{
    AndroidState *s = USB_ANDROID(dev);

    if (!qemu_chr_fe_backend_connected(&s->chr)) {
        error_setg(errp, "the property chardev is required");
        return;
    }
    dev->usb_desc = &phone;
    usb_desc_init(dev);
    s->in = usb_ep_get(dev, USB_TOKEN_IN, EP_IN);
    fifo8_create(&s->to_host, BUFFER);
    fifo8_create(&s->to_app, BUFFER);
    s->change = timer_new_ms(QEMU_CLOCK_VIRTUAL, android_change_mode, s);
    qemu_chr_fe_set_handlers(&s->chr, android_room, android_receive, android_event, NULL, s, NULL, true);
}

static void android_unrealize(USBDevice *dev)
{
    AndroidState *s = USB_ANDROID(dev);

    if (s->watch) {
        g_source_remove(s->watch);
    }
    timer_free(s->change);
    qemu_chr_fe_deinit(&s->chr, false);
    fifo8_destroy(&s->to_host);
    fifo8_destroy(&s->to_app);
}

static const VMStateDescription android_vmstate = {
    .name = TYPE_USB_ANDROID,
    .unmigratable = 1,
};

static const Property android_properties[] = {
    DEFINE_PROP_CHR("chardev", AndroidState, chr),
};

static void android_class_init(ObjectClass *klass, const void *data)
{
    DeviceClass *dc = DEVICE_CLASS(klass);
    USBDeviceClass *uc = USB_DEVICE_CLASS(klass);

    uc->product_desc   = "Android phone";
    uc->usb_desc       = &phone;
    uc->realize        = android_realize;
    uc->unrealize      = android_unrealize;
    uc->handle_reset   = android_reset;
    uc->handle_attach  = usb_desc_attach;
    uc->handle_control = android_control;
    uc->handle_data    = android_data;
    dc->vmsd           = &android_vmstate;
    set_bit(DEVICE_CATEGORY_USB, dc->categories);
    device_class_set_props(dc, android_properties);
}

static const TypeInfo android_type = {
    .name          = TYPE_USB_ANDROID,
    .parent        = TYPE_USB_DEVICE,
    .instance_size = sizeof(AndroidState),
    .class_init    = android_class_init,
};

static void android_register(void)
{
    type_register_static(&android_type);
}

type_init(android_register)
