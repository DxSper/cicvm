/* SPDX-License-Identifier: GPL-2.0-or-later */
#ifndef IDEMU_CIC_H
#define IDEMU_CIC_H
#include "hw/core/boards.h"
#include "target/sh4/cpu.h"
/* on-chip peripheral container: visible in P4 (0xE0000000+) and at physical 0x1C000000+ (area 7) */
extern MemoryRegion *cic_oc;
void cic_map_dual(MemoryRegion *mr, hwaddr p4);
void cic_soc_init(MemoryRegion *sysmem, SuperHCPU *cpu, MachineState *machine);
/* supply voltage reported by the IOC on channel 2 (status byte 5), in decivolts; 0 = default (CIC_VOLT or 11.6 V) */
extern volatile int cic_ioc_volt;
/* messages on an IPC channel of the IOC: sent to the CIC, received from it */
void cic_ioc_send(uint8_t ch, const uint8_t *d, unsigned len);
void cic_ioc_received(uint8_t ch, const uint8_t *d, unsigned len);
void cic_pci_init(MemoryRegion *sysmem, qemu_irq irq_fpga, qemu_irq irq_carmine, qemu_irq irq_usb, qemu_irq irq_dsp);
void cic_dmac_init(qemu_irq *irq);      /* one per channel */
/* hard disk registers in the FPGA: 0-7 command block, 14 control */
void cic_ata_init(MemoryRegion *sysmem, qemu_irq irq);
uint32_t cic_ata_read(unsigned reg);
void cic_ata_write(unsigned reg, uint32_t v);
/* MediaLB core of the FPGA, eight registers for each module */
void cic_mlb_init(qemu_irq irq);
uint32_t cic_mlb_read(unsigned module, unsigned reg);
void cic_mlb_write(unsigned module, unsigned reg, uint32_t v);
/* The picture that leaves the DSP: UYVY without padding, NULL when it plays nothing. The number changes with it. */
const uint8_t *cic_dsp_picture(unsigned *width, unsigned *height, uint32_t *number);
/* firmware that writes its pictures to the video memory */
void cic_mailbox_init(PCIDevice *device);
void cic_mailbox_reset(void);
void cic_mailbox_firmware(uint32_t word);       /* the words loaded, in order */
void cic_mailbox_start(void);
void cic_mailbox_unit(const uint8_t *unit, uint32_t size);
void cic_mailbox_picture(void);
/* I2C master of the Carmine */
#define CIC_I2C_BASE 0x500000
#define CIC_I2C_SIZE 0x14
void cic_i2c_init(void);
uint32_t cic_i2c_read(unsigned reg);
void cic_i2c_write(unsigned reg, uint32_t v);
#endif
