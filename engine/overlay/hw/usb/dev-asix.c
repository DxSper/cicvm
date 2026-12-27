/*
 * ASIX AX88172 USB 2.0 to Ethernet adapter, at full speed.
 *
 * Covers what QNX's devn-asix.so uses: the vendor requests, the MII registers of a PHY that always has a
 * 100 Mbit/s link, and raw Ethernet frames on the bulk endpoints. The driver never sends a multiple of 64 bytes.
 * SPDX-License-Identifier: GPL-2.0-or-later
 */
#include "qemu/osdep.h"
#include "qemu/iov.h"
#include "qemu/log.h"
#include "qemu/module.h"
#include "hw/core/qdev-properties.h"
#include "hw/usb/usb.h"
#include "migration/vmstate.h"
#include "net/net.h"
#include "qom/object.h"
#include "desc.h"

#define TYPE_USB_ASIX "usb-asix"
OBJECT_DECLARE_SIMPLE_TYPE(AsixState, USB_ASIX)

#define PACKET    64        /* bulk endpoints at full speed */
#define FRAME_MAX 1536
#define PHY       1

enum { EP_STATUS = 1, EP_IN, EP_OUT };

/* vendor requests */
enum {
    SOFT_MII = 0x06, READ_PHY = 0x07, WRITE_PHY = 0x08, READ_MII_OWNER = 0x09, HARD_MII = 0x0a, READ_SROM = 0x0b, READ_RX_CTL = 0x0f, WRITE_RX_CTL = 0x10,
    READ_IPG = 0x11, WRITE_IPG0 = 0x12, WRITE_IPG2 = 0x14, READ_FILTER = 0x15, WRITE_FILTER = 0x16,
    READ_MAC = 0x17, READ_PHY_ID = 0x19, READ_MEDIUM = 0x1a, WRITE_MEDIUM = 0x1b, READ_GPIO = 0x1e,
};

/* MII registers */
enum { BMCR, BMSR, PHYID1, PHYID2, ANAR, ANLPAR, MII_REGS = 32 };
#define RX_CTL_START    0x0080
#define RX_CTL_DEFAULT  0x0088      /* started, broadcasts accepted: devn-asix.so never sets them */
#define BMCR_RESET      0x8000
#define BMCR_RESTART    0x0200

struct AsixState {
    USBDevice dev;
    USBEndpoint *in;
    NICState *nic;
    NICConf conf;
    uint16_t mii[MII_REGS];
    uint16_t rx_ctl;
    uint8_t ipg[3], filter[8], medium, soft_mii;
    uint8_t rx[FRAME_MAX], tx[FRAME_MAX];
    unsigned rx_len, rx_pos, tx_len;
    bool rx_full, link_told;
};

enum { STR_MANUFACTURER = 1, STR_PRODUCT, STR_SERIAL };

static const USBDescStrings strings = {
    [STR_MANUFACTURER] = "ASIX Elec. Corp.",
    [STR_PRODUCT]      = "AX88172",
    [STR_SERIAL]       = "1",
};

static const USBDescIface interface = {
    .bNumEndpoints   = 3,
    .bInterfaceClass = USB_CLASS_VENDOR_SPEC,
    .eps = (USBDescEndpoint[]) {
        { .bEndpointAddress = USB_DIR_IN | EP_STATUS, .bmAttributes = USB_ENDPOINT_XFER_INT,
          .wMaxPacketSize = 8, .bInterval = 128 },
        { .bEndpointAddress = USB_DIR_IN | EP_IN, .bmAttributes = USB_ENDPOINT_XFER_BULK,
          .wMaxPacketSize = PACKET },
        { .bEndpointAddress = USB_DIR_OUT | EP_OUT, .bmAttributes = USB_ENDPOINT_XFER_BULK,
          .wMaxPacketSize = PACKET },
    },
};

static const USBDescDevice device = {
    .bcdUSB             = 0x0200,
    .bDeviceClass       = USB_CLASS_VENDOR_SPEC,
    .bMaxPacketSize0    = 8,
    .bNumConfigurations = 1,
    .confs = (USBDescConfig[]) {
        { .bNumInterfaces = 1, .bConfigurationValue = 1, .bmAttributes = USB_CFG_ATT_ONE, .bMaxPower = 100,
          .nif = 1, .ifs = &interface },
    },
};

static const USBDesc descriptor = {
    .id = { .idVendor = 0x0b95, .idProduct = 0x1720, .bcdDevice = 1, .iManufacturer = STR_MANUFACTURER,
            .iProduct = STR_PRODUCT, .iSerialNumber = STR_SERIAL },
    .full = &device,
    .str  = strings,
};

static void asix_reset_phy(AsixState *s)
{
    memset(s->mii, 0, sizeof(s->mii));
    s->mii[BMCR]   = 0x3100;    /* autonegotiation, 100 Mbit/s, full duplex */
    s->mii[BMSR]   = 0x782d;    /* link up, autonegotiation complete */
    s->mii[PHYID1] = 0x0022;
    s->mii[PHYID2] = 0x1619;
    s->mii[ANAR]   = 0x01e1;
    s->mii[ANLPAR] = 0x45e1;
}

static void asix_write_phy(AsixState *s, int reg, uint16_t value)
{
    if (reg == BMCR) {
        if (value & BMCR_RESET) {
            asix_reset_phy(s);
            return;
        }
        s->mii[BMCR] = value & ~BMCR_RESTART;
    } else if (reg == ANAR || reg > ANLPAR) {
        s->mii[reg] = value;
    }
}

static void asix_drop_rx(AsixState *s)
{
    s->rx_len = s->rx_pos = 0;
    s->rx_full = false;
}

static void asix_reset(USBDevice *dev)
{
    AsixState *s = USB_ASIX(dev);

    asix_reset_phy(s);
    s->tx_len = 0;
    s->rx_ctl = s->medium = s->soft_mii = 0;
    s->link_told = false;
    asix_drop_rx(s);
    qemu_flush_queued_packets(qemu_get_queue(s->nic));      /* the receiver is off: this drops them */
    s->rx_ctl = RX_CTL_DEFAULT;
    memset(s->filter, 0, sizeof(s->filter));
    memcpy(s->ipg, (uint8_t[]) { 0x15, 0x0c, 0x12 }, sizeof(s->ipg));
}

static int asix_reply(uint8_t *data, int length, const void *reply, int size)
{
    size = MIN(size, length);
    memcpy(data, reply, size);
    return size;
}

static void asix_control(USBDevice *dev, USBPacket *p, int request, int value, int index, int length, uint8_t *data)
{
    AsixState *s = USB_ASIX(dev);
    uint8_t word[2] = { 0, 0 };

    if (usb_desc_handle_control(dev, p, request, value, index, length, data) >= 0) {
        return;
    }
    if ((request >> 8) == (USB_DIR_IN | USB_TYPE_VENDOR | USB_RECIP_DEVICE)) {
        switch (request & 0xff) {
        case READ_PHY:
            stw_le_p(word, (value & 0x1f) == PHY ? s->mii[index % MII_REGS] : 0xffff);
            p->actual_length = asix_reply(data, length, word, 2);
            return;
        case READ_MII_OWNER:
            p->actual_length = asix_reply(data, length, &s->soft_mii, 1);
            return;
        case READ_RX_CTL:
            stw_le_p(word, s->rx_ctl);
            p->actual_length = asix_reply(data, length, word, 2);
            return;
        case READ_PHY_ID:
            word[0] = 0xe0;     /* no second PHY */
            word[1] = PHY;
            p->actual_length = asix_reply(data, length, word, 2);
            return;
        case READ_IPG:
            p->actual_length = asix_reply(data, length, s->ipg, sizeof(s->ipg));
            return;
        case READ_FILTER:
            p->actual_length = asix_reply(data, length, s->filter, sizeof(s->filter));
            return;
        case READ_MAC:
            p->actual_length = asix_reply(data, length, s->conf.macaddr.a, 6);
            return;
        case READ_MEDIUM:
            p->actual_length = asix_reply(data, length, &s->medium, 1);
            return;
        case READ_SROM:
        case READ_GPIO:
            p->actual_length = asix_reply(data, length, word, 2);
            return;
        }
    } else if ((request >> 8) == (USB_DIR_OUT | USB_TYPE_VENDOR | USB_RECIP_DEVICE)) {
        switch (request & 0xff) {
        case SOFT_MII:
        case HARD_MII:
            s->soft_mii = (request & 0xff) == SOFT_MII;
            break;
        case WRITE_PHY:
            if ((value & 0x1f) == PHY && length >= 2) {
                asix_write_phy(s, index % MII_REGS, lduw_le_p(data));
            }
            break;
        case WRITE_RX_CTL:
            s->rx_ctl = value;
            break;
        case WRITE_IPG0 ... WRITE_IPG2:
            s->ipg[(request & 0xff) - WRITE_IPG0] = value;
            break;
        case WRITE_FILTER:
            memcpy(s->filter, data, MIN(length, sizeof(s->filter)));
            break;
        case WRITE_MEDIUM:
            s->medium = value;
            break;
        }
        return;                 /* the others set power and GPIO: nothing to emulate */
    }
    qemu_log_mask(LOG_UNIMP, "usb-asix: request %04x value %04x index %04x length %d\n",
                  request, value, index, length);
    p->status = USB_RET_STALL;
}

static void asix_data(USBDevice *dev, USBPacket *p)
{
    AsixState *s = USB_ASIX(dev);
    size_t size = p->iov.size;

    if (p->pid == USB_TOKEN_IN && p->ep->nr == EP_IN && s->rx_full) {
        size = MIN(size, s->rx_len - s->rx_pos);
        usb_packet_copy(p, s->rx + s->rx_pos, size);
        s->rx_pos += size;
        /* A short packet, empty if need be, ends the frame. */
        if (size < p->iov.size || size % PACKET) {
            asix_drop_rx(s);
            qemu_flush_queued_packets(qemu_get_queue(s->nic));
        }
    } else if (p->pid == USB_TOKEN_IN && p->ep->nr == EP_STATUS && !s->link_told) {
        uint8_t link_up[8] = { 0xa1, 0, 1 };

        usb_packet_copy(p, link_up, MIN(size, sizeof(link_up)));
        s->link_told = true;
    } else if (p->pid == USB_TOKEN_IN) {
        p->status = USB_RET_NAK;
    } else if (p->ep->nr == EP_OUT) {
        size_t room = MIN(size, sizeof(s->tx) - s->tx_len);

        usb_packet_copy(p, s->tx + s->tx_len, room);
        s->tx_len += room;
        p->actual_length = size;
        if (size == 0 || size % PACKET) {
            qemu_send_packet(qemu_get_queue(s->nic), s->tx, s->tx_len);
            s->tx_len = 0;
        }
    } else {
        p->status = USB_RET_STALL;
    }
}

static ssize_t asix_receive(NetClientState *nc, const uint8_t *frame, size_t size)
{
    AsixState *s = qemu_get_nic_opaque(nc);

    /* Every frame of the private network is for the guest: no address filter. */
    if (!(s->rx_ctl & RX_CTL_START) || size > sizeof(s->rx)) {
        return size;
    }
    if (s->rx_full) {
        return 0;               /* queued until the driver has read the previous frame */
    }
    memcpy(s->rx, frame, size);
    s->rx_len = size;
    s->rx_pos = 0;
    s->rx_full = true;
    usb_wakeup(s->in, 0);
    return size;
}

static NetClientInfo asix_net_info = {
    .type = NET_CLIENT_DRIVER_NIC,
    .size = sizeof(NICState),
    .receive = asix_receive,
};

static void asix_realize(USBDevice *dev, Error **errp)
{
    AsixState *s = USB_ASIX(dev);

    usb_desc_init(dev);
    s->in = usb_ep_get(dev, USB_TOKEN_IN, EP_IN);
    qemu_macaddr_default_if_unset(&s->conf.macaddr);
    s->nic = qemu_new_nic(&asix_net_info, &s->conf, TYPE_USB_ASIX, dev->qdev.id, &dev->qdev.mem_reentrancy_guard, s);
    qemu_format_nic_info_str(qemu_get_queue(s->nic), s->conf.macaddr.a);
}

static void asix_unrealize(USBDevice *dev)
{
    qemu_del_nic(USB_ASIX(dev)->nic);
}

static const VMStateDescription asix_vmstate = {
    .name = TYPE_USB_ASIX,
    .unmigratable = 1,
};

static const Property asix_properties[] = {
    DEFINE_NIC_PROPERTIES(AsixState, conf),
};

static void asix_class_init(ObjectClass *klass, const void *data)
{
    DeviceClass *dc = DEVICE_CLASS(klass);
    USBDeviceClass *uc = USB_DEVICE_CLASS(klass);

    uc->product_desc   = "ASIX AX88172 USB Ethernet";
    uc->usb_desc       = &descriptor;
    uc->realize        = asix_realize;
    uc->unrealize      = asix_unrealize;
    uc->handle_reset   = asix_reset;
    uc->handle_attach  = usb_desc_attach;
    uc->handle_control = asix_control;
    uc->handle_data    = asix_data;
    dc->vmsd           = &asix_vmstate;
    set_bit(DEVICE_CATEGORY_NETWORK, dc->categories);
    device_class_set_props(dc, asix_properties);
}

static const TypeInfo asix_type = {
    .name          = TYPE_USB_ASIX,
    .parent        = TYPE_USB_DEVICE,
    .instance_size = sizeof(AsixState),
    .class_init    = asix_class_init,
};

static void asix_register(void)
{
    type_register_static(&asix_type);
}

type_init(asix_register)
