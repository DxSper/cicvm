/* IDEmu CIC: SH7785 on-chip and board peripherals.
 * SPDX-License-Identifier: GPL-2.0-or-later
 */
#include "qemu/osdep.h"
#include "qemu/log.h"
#include "qapi/error.h"
#include "hw/core/sysbus.h"
#include "hw/core/irq.h"
#include "hw/sh4/sh.h"
#include "hw/core/qdev-properties.h"
#include "hw/core/qdev-properties-system.h"
#include "hw/misc/unimp.h"
#include "system/system.h"
#include "hw/sh4/sh_intc.h"
#include "hw/timer/tmu012.h"
#include "cic.h"
#include "hw/sh4/cic_snap.h"

/*
 * SH7785 INT2 interrupt controller (INTEVT 0x400..0xFE0): QNX (system page callouts) reads the code in
 * INTEVT, computes the priority field in INT2PRIn (0xFFD40000 + off) from the index (INTEVT-0x400)/0x20
 * and masks/unmasks by writing 0/value to that 8-bit field.
 * The table below was read from guest memory ("id" callout of startup 008_090_002).
 */
enum {
    UNUSED = 0,
    TMU0, TMU1, TMU2_TUNI, TMU2_TICPI,
    SCIF0_ERI, SCIF0_RXI, SCIF0_BRI, SCIF0_TXI,
    SCIF1_ERI, SCIF1_RXI, SCIF1_BRI, SCIF1_TXI,
    SCIF2, SCIF3, WDT,
    SCIF0, SCIF1,           /* groups (one priority field for the 4 events) */
    PCIB,                   /* Carmine interrupt (PCI INTA of slot 5): QNX irq 2 = IRL 2 = INTEVT 0x240 */
    PCIA,                   /* FPGA interrupt (PCI INTA): QNX irq 10 (kernel vector 106) = IRL 10 = INTEVT 0x340 */
    USB_PCI,                /* USB host controller interrupt (PCI slot 2): QNX irq 4 = IRL 4 = INTEVT 0x280 (pci.cfg: setirq -s 2 -i 4) */
    DSP,                    /* video decoder (PCI slot 3): QNX irq 0 = IRL 0 = INTEVT 0x200 */
    DMAC0, DMAC1,           /* groups of six channels */
    DMINT0, DMINT1, DMINT2, DMINT3, DMINT4, DMINT5, DMINT6, DMINT7, DMINT8, DMINT9, DMINT10, DMINT11,
    IDE,                    /* disk drives behind the FPGA: QNX irq 12 = IRL 12 = INTEVT 0x380 */
    MLB,                    /* MediaLB core of the FPGA: QNX irq 8 = IRL 8 = INTEVT 0x300 */
    NR_SOURCES,
};

#define FPGA_IRL 10
#define CARMINE_IRL 2
#define USB_IRL 4
#define IDE_IRL 12
#define DSP_IRL 0
#define MLB_IRL 8

static struct intc_vect vectors[] = {
    INTC_VECT(WDT, 0x560),
    INTC_VECT(TMU0, 0x580), INTC_VECT(TMU1, 0x5a0),
    INTC_VECT(TMU2_TUNI, 0x5c0), INTC_VECT(TMU2_TICPI, 0x5e0),
    INTC_VECT(SCIF0_ERI, 0x700), INTC_VECT(SCIF0_RXI, 0x720),
    INTC_VECT(SCIF0_BRI, 0x740), INTC_VECT(SCIF0_TXI, 0x760),
    INTC_VECT(SCIF1_ERI, 0x780), INTC_VECT(SCIF1_RXI, 0x7a0),
    INTC_VECT(SCIF1_BRI, 0x7c0), INTC_VECT(SCIF1_TXI, 0x7e0),
    INTC_VECT(DMINT0, 0x620), INTC_VECT(DMINT1, 0x640), INTC_VECT(DMINT2, 0x660),
    INTC_VECT(DMINT3, 0x680), INTC_VECT(DMINT4, 0x6a0), INTC_VECT(DMINT5, 0x6c0),
    INTC_VECT(DMINT6, 0x880), INTC_VECT(DMINT7, 0x8a0), INTC_VECT(DMINT8, 0x8c0),
    INTC_VECT(DMINT9, 0x8e0), INTC_VECT(DMINT10, 0x900), INTC_VECT(DMINT11, 0x920),
    INTC_VECT(SCIF2, 0x980), INTC_VECT(SCIF3, 0x9a0),
    INTC_VECT(PCIB, 0x200 + CARMINE_IRL * 0x20),
    INTC_VECT(PCIA, 0x200 + FPGA_IRL * 0x20),     /* IRL n = INTEVT 0x200 + n*0x20 (QNX id callout) */
    INTC_VECT(IDE, 0x200 + IDE_IRL * 0x20),
    INTC_VECT(DSP, 0x200 + DSP_IRL * 0x20),
    INTC_VECT(MLB, 0x200 + MLB_IRL * 0x20),
    INTC_VECT(USB_PCI, 0x200 + USB_IRL * 0x20),   /* USB host (slot 2) = IRL 4 = INTEVT 0x280 */
};

static struct intc_group groups[] = {
    INTC_GROUP(SCIF0, SCIF0_ERI, SCIF0_RXI, SCIF0_BRI, SCIF0_TXI),
    INTC_GROUP(SCIF1, SCIF1_ERI, SCIF1_RXI, SCIF1_BRI, SCIF1_TXI),
    INTC_GROUP(DMAC0, DMINT0, DMINT1, DMINT2, DMINT3, DMINT4, DMINT5),
    INTC_GROUP(DMAC1, DMINT6, DMINT7, DMINT8, DMINT9, DMINT10, DMINT11),
};

static struct intc_prio_reg prio_registers[] = {
    { 0xffd40000, 0, 32, 8, { TMU0, TMU1, TMU2_TUNI, TMU2_TICPI } },       /* INT2PRI0 */
    { 0xffd40008, 0, 32, 8, { SCIF0, SCIF1, SCIF2, SCIF3 } },              /* INT2PRI2 */
    { 0xffd4000c, 0, 32, 8, { 0, 0, WDT, 0 } },                            /* INT2PRI3 */
    { 0xffd40010, 0, 32, 8, { 0, DMAC0, DMAC1, 0 } },                      /* INT2PRI4 */
    { 0xffd40100, 0, 32, 8, { PCIA, PCIB, USB_PCI, DSP } },                  /* not a real register: it declares the sources, enabled in cic_init */
};

static struct intc_desc intc;

/*
 * IRL interrupt masking in INT2: the QNX id callout masks a source by writing 1<<(31-n) to INT2MSKR
 * (0xffd40080) and the unmask one clears the bit in INT2MSKCR (0xffd40084). 0xffd00024 (INTC status) must
 * be > 0x0f000000 for the callout to accept the event.
 */
static uint32_t irl_mask = 0xffffffff;
static const int pci_irl[] = { FPGA_IRL, CARMINE_IRL, USB_IRL, IDE_IRL, DSP_IRL, MLB_IRL };
static const int pci_src[] = { PCIA, PCIB, USB_PCI, IDE, DSP, MLB };
static bool pci_line[ARRAY_SIZE(pci_irl)];

static void fpga_update(void)
{
    for (int i = 0; i < ARRAY_SIZE(pci_irl); i++) {
        qemu_set_irq(intc.irqs[pci_src[i]], pci_line[i] && !(irl_mask & (1u << (31 - pci_irl[i]))));
    }
}

static uint64_t msk_read(void *o, hwaddr a, unsigned sz) { return irl_mask; }
static void msk_write(void *o, hwaddr a, uint64_t v, unsigned sz)
{
    if (a == 0) {
        irl_mask |= v;
    } else {
        irl_mask &= ~v;
    }
    fpga_update();
}
static const MemoryRegionOps msk_ops = { .read = msk_read, .write = msk_write, .endianness = DEVICE_NATIVE_ENDIAN,
                                         .valid.min_access_size = 4, .valid.max_access_size = 4 };
static uint64_t st_read(void *o, hwaddr a, unsigned sz) { return 0x1f000000; }
static void st_write(void *o, hwaddr a, uint64_t v, unsigned sz) { }
static const MemoryRegionOps st_ops = { .read = st_read, .write = st_write, .endianness = DEVICE_NATIVE_ENDIAN,
                                        .valid.min_access_size = 4, .valid.max_access_size = 4 };

static void fpga_irq_set(void *o, int n, int level)   /* n: index in pci_irl */
{
    if (n >= 0 && n < ARRAY_SIZE(pci_irl)) {
        pci_line[n] = level;
    }
    fpga_update();
}

static DeviceState *cic_scif(MemoryRegion *sysmem, hwaddr base, int idx,
                             int eri, int rxi, int bri, int txi)
{
    DeviceState *dev = qdev_new("cic-scif");
    SysBusDevice *sb = SYS_BUS_DEVICE(dev);
    if (serial_hd(idx)) {
        qdev_prop_set_chr(dev, "chardev", serial_hd(idx));
    }
    qdev_prop_set_bit(dev, "single-irq", eri == 0);     /* eri = 0: txi vector only (SCIF2) */
    sysbus_realize_and_unref(sb, &error_fatal);
    cic_map_dual(sysbus_mmio_get_region(sb, 0), base);
    if (eri) {
        qdev_connect_gpio_out_named(dev, "eri", 0, intc.irqs[eri]);
        qdev_connect_gpio_out_named(dev, "rxi", 0, intc.irqs[rxi]);
        qdev_connect_gpio_out_named(dev, "bri", 0, intc.irqs[bri]);
    }
    qdev_connect_gpio_out_named(dev, "txi", 0, intc.irqs[txi]);
    return dev;
}

static void cic_soc_snap(CicSnapIO *io, void *opaque)
{
    CIC_SNAP(io, irl_mask); CIC_SNAP(io, pci_line);
    CIC_SNAP(io, intc.pending);
    for (int i = 0; i < intc.nr_sources; i++) {
        CIC_SNAP(io, intc.sources[i].asserted);
        CIC_SNAP(io, intc.sources[i].enable_count);
        CIC_SNAP(io, intc.sources[i].pending);
    }
    for (int i = 0; i < intc.nr_prio_regs; i++) {
        CIC_SNAP(io, intc.prio_regs[i].value);
    }
}

void cic_soc_init(MemoryRegion *sysmem, SuperHCPU *cpu, MachineState *machine)
{
    MemoryRegion *rootmem = sysmem;
    /* everything else: log accesses (-d unimp) instead of aborting (low priority: real devices win) */
    if (getenv("CIC_CATCHALL")) {
        create_unimplemented_device("catch-all", 0x0, 0x100000000ULL);
    }
    create_unimplemented_device("sh7785-p4", 0xfc000000, 0x04000000);
    create_unimplemented_device("sh7785-a7", 0x1c000000, 0x04000000);

    /* on-chip peripherals exist only in P4 (0xE0000000+): own container exposed through an alias */
    sysmem = cic_oc;

    sh_intc_init(sysmem, &intc, NR_SOURCES, NULL, 0, _INTC_ARRAY(prio_registers));
    sh_intc_register_sources(&intc, _INTC_ARRAY(vectors), _INTC_ARRAY(groups));
    cpu->env.intc_handle = &intc;

    cic_snap_register(cic_soc_snap, NULL);

    tmu012_init(sysmem, 0x1fd80000, TMU012_FEAT_TOCR | TMU012_FEAT_3CHAN | TMU012_FEAT_EXTCLK,
                49500000, intc.irqs[TMU0], intc.irqs[TMU1], intc.irqs[TMU2_TUNI], intc.irqs[TMU2_TICPI]);

    cic_scif(sysmem, 0xffea0000, 0, SCIF0_ERI, SCIF0_RXI, SCIF0_BRI, SCIF0_TXI);
    cic_scif(sysmem, 0xffeb0000, 1, SCIF1_ERI, SCIF1_RXI, SCIF1_BRI, SCIF1_TXI);
    /* SCIF2: third UART (single vector 0x980); IDEmu uses it for the slog log (/dev/ser3), leaving SCIF0 (/dev/ser2) to the GPS */
    cic_scif(sysmem, 0xffec0000, 2, 0, 0, 0, SCIF2);

    {
        /*
         * FPGA interrupt (IRL 10, INTEVT 0x340) wired to the CPU; CIC_FPGA_IRQ=0 disables it (debugging).
         */
        if (!(getenv("CIC_FPGA_IRQ") && getenv("CIC_FPGA_IRQ")[0] == '0')) {
            static MemoryRegion msk_mr, st_mr;
            memory_region_init_io(&msk_mr, NULL, &msk_ops, NULL, "int2mskr", 8);
            cic_map_dual(&msk_mr, 0xffd40080);
            memory_region_init_io(&st_mr, NULL, &st_ops, NULL, "intc-status", 4);
            cic_map_dual(&st_mr, 0xffd00024);
            sh_intc_toggle_source(&intc.sources[PCIA], 1, 0);
            sh_intc_toggle_source(&intc.sources[PCIB], 1, 0);
            sh_intc_toggle_source(&intc.sources[USB_PCI], 1, 0);
            sh_intc_toggle_source(&intc.sources[DSP], 1, 0);
        }
    }
    cic_pci_init(rootmem, qemu_allocate_irq(fpga_irq_set, NULL, 0), qemu_allocate_irq(fpga_irq_set, NULL, 1),
                 qemu_allocate_irq(fpga_irq_set, NULL, 2), qemu_allocate_irq(fpga_irq_set, NULL, 4));
    cic_dmac_init(&intc.irqs[DMINT0]);
    cic_ata_init(rootmem, qemu_allocate_irq(fpga_irq_set, NULL, 3));
    cic_mlb_init(qemu_allocate_irq(fpga_irq_set, NULL, 5));
}
