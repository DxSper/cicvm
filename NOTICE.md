# Notice

cicvm is free software under the GNU GPL, version 2 or later. See [LICENSE](LICENSE).

It builds on:

- [QEMU](https://www.qemu.org) 11.1.2, GPL-2.0. `engine/build.sh` downloads the official release and applies `engine/overlay` and `engine/patches`. Each release carries the QEMU source it was built from.
- [IDEmu](https://github.com/herrbimmer/IDEmu), whose SH7785 and CIC board models for QEMU are GPL-2.0-or-later. The descriptions of the iDrive telegrams and of the GPS greeting also come from its research. Required Notice: Copyright 2026 IDEmu contributors.
- [libslirp](https://gitlab.freedesktop.org/slirp/libslirp), BSD-3-Clause, for the network. `engine/build.sh` downloads the revision QEMU names.
- [bmw-cic-emulator](https://github.com/isaacrivas10/bmw-cic-emulator), GPL-2.0-or-later patches: the ideas of per-ASID translation tables and of sleeping in the idle loop. The address translation of `ocbp` and `ocbwb` (`engine/patches/0008`) follows its patch 0009. Its published measurements in a car describe the messages of `/dev/ipc/ioc/ch4`. The layout of the clock's message, and the idea of following the CIC of a real car, also come from it.
- [bmw-cic-mmi](https://github.com/wdijahah/bmw-cic-mmi): the engine follows the memory layout that its CarPlay plugin and DSP firmware agree on. None of its code is included.

The Windows engine ships with libslirp, and GLib, GNU libiconv, gettext's libintl, PCRE2, winpthreads and zlib, unmodified, from the [MSYS2](https://packages.msys2.org) packages.

No BMW, Harman or QNX software is included. You supply images made from files you are entitled to use.

This project is not affiliated with or endorsed by BMW AG, Harman, BlackBerry QNX or Renesas. Their names and trademarks only say what the emulator runs.
