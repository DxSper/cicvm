# Engine

The engine is QEMU 11.1.2 for SH-4 with a CIC board. `engine/overlay` holds new files, `engine/patches` the changes to QEMU:

| Patch | Purpose |
| --- | --- |
| `0001-cic-machine` | board, SH7785 peripherals, monitor commands |
| `0002-sh4-tlb` | address space switches without a TLB flush |
| `0003-timer-snapshot` | timer state in the snapshots |
| `0004-idle` | sleep in the kernel's idle loop, optional time skip |
| `0005-windows-copy-without-symlinks` | build without the symbolic link privilege |
| `0006-gdb-breakpoints` | breakpoints that also stop chained code |
| `0007-ohci-long-writes` | USB writes above 2 KB, which made the CIC lose the stick |
| `0008-ocbp-translation` | `ocbp` translates its address, which the QNX kernel relies on |
| `0009-usb-devices` | build of the USB Ethernet adapter and of the Android phone |
| `0010-windows-socket-close` | on Windows, closing a connection really closes it |
| `0011-fpu-disabled` | `fschg`, `frchg` and `fpchg` respect a disabled FPU, or they change the registers of another thread |
| `0012-fldi-double` | `fldi0` and `fldi1` run in double precision too, as `cosf(0)` of the CIC's `libm` needs: `io-display` died when a program set the hue of a layer |
| `0013-second-level-tlb` | a larger TLB behind the 64 entries of the processor |

## What makes it fast

**Address spaces.** QNX passes messages between processes, so it switches address space thousands of times a second. QEMU drops its host translation tables on each switch. Here the tables of recent address spaces are set aside and swapped back in. Translated code does not depend on the address space, so it is never duplicated. One address can lead to a different page in each set of tables, so a page is marked as written by its physical address, not its virtual one.

**TLB misses.** The processor holds 64 translations and the kernel refills them in software, about 55,000 times a second on a CIC that does nothing. 99.8 % of these refills load a translation the kernel has already loaded and not changed since. The engine remembers them and answers the miss itself, which leaves about 100 refills a second.

The difficulty is to forget them in time, because the kernel only clears what it finds in the 64 entries. The engine recognises its two clearing loops by their code and reads the range or the address space from the registers. Anything else that looks at the TLB empties the memory. The ten windows through which the kernel copies between processes are forgotten each time it has used them all.

**Idle.** The CIC kernel has no sleep instruction: its idle thread loops on a kernel call. The processor sleeps after 8 uninterrupted passes, and never before the first interrupt. Sleeping at once would delay work that the kernel finishes from this loop.

`cicvm warp on` skips idle time instead of sleeping through it. The guest's clock then runs ahead of real time.

`cicvm stats` prints counters for all three.

## Starting the CIC

Some CIC programs have deadlines at start-up, and a slow or busy computer misses them. cicvm therefore boots with `-icount`: the guest's clock follows the instructions it executes, so the start is the same on every computer. The VM is then saved and resumed in an engine that follows real time. The snapshot carries the time of its clock, because the timers of the CIC expire at a time of that clock.

`HmiMain` also has a race at start-up. A high-priority thread spins until another one has finished an initialisation, and so keeps it from running: the CIC hangs for good. cicvm boots again when this happens.

The last job of a start, `check_metrics.sh`, writes to the terminal of the root shell. cicvm takes the `ready` snapshot after it.

`cicvm reboot` does the same from the current flash and EEPROM.

## Hard disk

The disk is an ATA drive behind the FPGA, in `cic_ata.c`. Its contents are memory of the VM, at an address the CIC does not use, so snapshots restore it like the rest. It transfers without DMA. cicvm makes the partitions and their empty QNX6 file systems itself (`cicvm/disk.py`).

## Video decoder

`cic_dsp.c` stands in for the DM642, a signal processor on the PCI bus. The CIC's driver loads the real firmware into it, but nothing executes that firmware: the device answers the loader and the message queues as it would, and takes the H.264 out of the stream channel. cicvm decodes it with PyAV and sends the pictures back. The driver copies with the DMA controller of the SH7785, which is in the same file. `cicvm video` reads the result ([how to use it](agents.md#video-decoder)).

The CIC shows these pictures through the capture unit of its graphics chip and layer L1. `dev-videoctrl` sets both up, but gives up when it does not find the ADV7180 that digitizes the analogue inputs: `cic_i2c.c` has one, without any signal. Layer L1 can also show YCbCr pictures that a program writes to the video memory.

The DSP firmware of bmw-cic-mmi writes its pictures there itself. `cic_mailbox.c` does it in its place, when the loaded firmware contains the identifier of that interface: a unit in the stream names a page of the CIC's memory, where the CIC gives three buffers and the DSP says which picture is done.

## Auxiliary processor

`cic_pci.c` answers for the IOC, the small processor that the CIC talks to through the FPGA: power state, EEPROM, and the MOST network of the car. A line `c 4 <hex>` on the `CIC_INPUT` socket sends a frame on channel 4, once the driver has room for it; what the CIC sends comes out of `CIC_OUTPUT` in the same form.

## MOST network

The CIC is the master of the network, and three parts let it start:

- `cic_mlb.c` has the four modules of the MediaLB core in the FPGA, which the CIC's driver looks for. They carry sound and packets in the car, and nothing here.
- Channel 3 tells the CIC about the state of the network, and channel 4 carries the messages. `cicvm/car.py` is the other end of both: it announces a ring of two nodes, tells the CIC which function blocks the car has, and answers those who subscribe to them.
- IDEmu builds the start image for a board without MOST, with a change that skips the network. `cicvm/image.py` undoes it in the copy that each VM starts from.

The CIC takes the ignition as off when it has not heard about it for 5 seconds, so the car repeats it.

## Known limits

- The car answers for the ignition, the clock, the on-board computer and its controls. The CIC keeps asking for the rest, such as the parking sensors and the gearbox.
- There is no amplifier and no telephone.
- The capture unit always takes the whole picture: the input viewport of `dev-videoctrl` is ignored.
- The analogue video inputs have no signal, so there is no TV or camera picture.
- There is no DVD drive.
- When the computer is too slow, QEMU merges timer ticks and the guest's clock falls behind.
- A VM shares the processor with the other programs. When they take all of it, a start or a command takes several times longer.
- The CIC's shell sometimes loses its standard output, about once in 1000 long pipelines, more often on a busy computer. This is a race in the CIC's own software: `dup2` in its `libc` closes the target before copying, a signal such as the end of a child can interrupt it in between, and `ksh` ignores the error. `cicvm sh` fails at once and restores the shell; a script run by the CIC gets no such help.
- The CIC's images start two flash drivers on the same chip, and neither sees what the other writes. Once `/mnt/HBpersistence` is about two thirds full, the CIC can report `Corrupted file system detected`. Load a snapshot to go back to a sound flash.

## Monitor commands

cicvm sends these commands through QEMU's JSON monitor (QMP) using `human-monitor-command`. This avoids the interactive terminal's redraws and sends even an 8 KiB EEPROM write in one request. The client skips asynchronous events while waiting for the reply.

| Command | Purpose |
| --- | --- |
| `cic_snap save\|load\|write FILE\|read FILE\|verify\|info` | snapshot in memory, or to a file |
| `cic_e2p get\|set\|arm\|trace\|status` | EEPROM content and faults |
| `cic_warp on\|off` | idle time skip |
| `cic_stats` | counters |

## Build

In an MSYS2 MINGW64 shell:

```sh
pacman -S --needed base-devel git mingw-w64-x86_64-{toolchain,glib2,pixman,pkgconf,ninja,python,python-setuptools}
engine/build.sh
```

The result is in `engine/dist`, which cicvm uses before an installed engine. It needs a processor with AVX2.

## Packaging a Windows release

The Python package carries the SHA-256 digest of each engine file in `cicvm/engine_files.json`. This lets setup reuse a matching installation after a Python-only update. A locally built engine outside the installation directory is independent of this manifest.

After testing a new engine, generate the manifest from its final ZIP and commit it with the engine changes before building the wheel. To check a release without writing any files, use the second command alone.

```sh
python tools/engine_manifest.py cicvm-engine-windows-x64.zip
python tools/engine_manifest.py --check cicvm-engine-windows-x64.zip
```
