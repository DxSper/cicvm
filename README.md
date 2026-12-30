# cicvm

[![CI](https://github.com/DxSper/cicvm/actions/workflows/ci.yml/badge.svg)](https://github.com/DxSper/cicvm/actions/workflows/ci.yml)
[![Engine](https://github.com/DxSper/cicvm/actions/workflows/engine.yml/badge.svg)](https://github.com/DxSper/cicvm/actions/workflows/engine.yml)
[![Release](https://img.shields.io/github/v/release/DxSper/cicvm)](https://github.com/DxSper/cicvm/releases/latest)
[![Downloads](https://img.shields.io/github/downloads/DxSper/cicvm/total)](https://github.com/DxSper/cicvm/releases)
[![Stars](https://img.shields.io/github/stars/DxSper/cicvm)](https://github.com/DxSper/cicvm/stargazers)
[![License](https://img.shields.io/badge/license-GPL--2.0--or--later-blue)](LICENSE)

The CIC is the computer behind the iDrive screen of BMWs built around 2008 to 2013. cicvm runs its original software (QNX 6.3 on an SH7785) in a virtual machine on your PC, so you can develop and test for it without the car, from a window or a terminal.

![The cicvm interface](docs/images/interface.png)

- Root shell on the CIC, with exit status, from your own terminal
- Snapshots of the whole machine: flash, hard disk and EEPROM included
- USB sticks made from a folder, and files read back from them
- Files and folders copied to and from the running CIC
- Display, iDrive controller and system log, live
- The car's MOST network: ignition, volume knob, steering wheel, clock and on-board computer, with the speed, range and consumption you choose
- The messages of a real car, live or recorded, played to the CIC of the VM
- EEPROM write faults, to test code that must survive a power cut
- The CIC's video decoder: H.264 sent by a program shows on the display, and can be recorded. The [bmw-cic-mmi](docs/agents.md#carplay) DSP firmware for CarPlay works too
- Several VMs at once, with a record of what each person or agent did

## Install

You need Windows 10 or later, a 64-bit processor with AVX2, Python 3.11 and two images, `ifs.bin` and `flash.img`. Build the images with [IDEmu](https://github.com/herrbimmer/IDEmu) from software you are entitled to use: it writes them to its `cic` folder. None is distributed here.

```sh
pip install https://github.com/DxSper/cicvm/releases/download/v1.15.1/cicvm-1.15.1-py3-none-any.whl
cicvm setup path/to/IDEmu/cic
```

`setup` installs the engine and copies your images. After an upgrade, run `cicvm quit` and `cicvm setup` again.
If the installed engine files still match, setup reuses them offline. Missing or changed engine files trigger a fresh download.

Run `cicvm doctor --offline` to check the local installation without starting the service. Run `cicvm doctor` to check the service as well.

If Windows locks a file during an update, `setup` puts the previous files back. After an interruption,
run `cicvm doctor`. If it reports an incomplete firmware installation, run `cicvm setup` again with the original image folder.

### Install the engine offline

Once the Python package and its dependencies are installed, copy `cicvm-engine-windows-x64.zip` from the matching GitHub release to the PC. Leave it zipped.

```powershell
cicvm setup path/to/IDEmu/cic --engine-zip .\cicvm-engine-windows-x64.zip
cicvm doctor --offline
```

For a Python-only upgrade, `cicvm setup --offline` reuses a matching engine and reports an error if it needs the ZIP.

## Use

```console
$ cicvm up
default is ready (1.4 s)

$ cicvm sh uname -a
QNX l6target 6.3.2 2009/10/30-15:33:18EDT HB_SH7785 shle

$ cicvm snap save clean
$ cicvm usb plug ./stick
/mnt/umass00100t6

$ cicvm sh 'ksh /mnt/umass00100t6/run.sh'
hello from the stick

$ cicvm usb unplug
$ cicvm snap load clean
clean restored in 31 ms

$ cicvm ui
```

The first `up` boots the CIC, which takes one to three minutes. If several VMs start together, one boots and they all resume from the same snapshot. Each VM then runs independently. Use `reboot` to test what survives a power cut.

To try a second installer from the same starting point, run `cicvm -n second up --snapshot clean`. The new VM loads `clean` directly and leaves the first VM alone.

| Command | |
| --- | --- |
| `up` `down` `pause` `reboot` `ls` | power |
| `sh` `console` | root shell: one command, or a session |
| `push` `pull` | copy a file or a folder into the CIC, or out of it |
| `install` | try an installer: plug its folder, run it, unplug, list what changed |
| `changes` | what an installer changed in the flash, hard disk and EEPROM |
| `log` `wait` | system log: read, follow, wait for a line |
| `shot` `key` `turn` `volume` | display and controls |
| `capture` | [save the screen, recent log and VM status](docs/agents.md#inspect-a-failure) |
| `play` `expect` | [check or run a script on one or more VMs](docs/agents.md#compare-two-vms), compare the display with a picture |
| `car` | speed, range, consumption |
| `record` `replay` `mirror` | messages of a real car: record, play, or follow live |
| `most` `listen` | send any other message of the car, watch both directions |
| `video` | record what the CIC sends to its video decoder |
| `usb` | plug, unplug, list and get files |
| `net` | network adapter: plug, open ports, unplug |
| `phone` | simulated Android phone, for Android Auto |
| `snap` | save, load, verify, list, remove, prune |
| `eeprom` | read, write, save, load, faults, trace |
| `warp` `stats` | idle time skip, engine counters |
| `doctor` `test` | installation check, and a full trial: USB install, copies, network, reboot, restore |
| `activity` `ui` | who did what, interface |

`-n NAME` selects another VM, `--json` prints JSON. `cicvm COMMAND --help` has the details.

## Interface

`cicvm ui` opens it in the browser. It shows the same VMs as the terminal, so you can follow what a script does while it runs.

- The display takes the mouse wheel, Page Up and Page Down to turn, the arrow keys, Enter, Escape, `M` for the menu and `O` for options. The knob on the right does the same.
- Log, Terminal, Activity and Video open from the bar under the display. The log shows up to 5,000 recent lines or two million characters. Use `cicvm log` for the full log. Network, Android phone, Snapshots and Engine unfold on the right.
- Open Snapshots and choose Verify to check a backup without loading it. This also works while the VM is off.
- Car follows the trip values set by other clients. Opening it leaves a paused VM asleep. Edits take effect when you commit the field.
- CPU is the average over the last minute. 100% is one processor core. An idle CIC still takes about a third of one: pause a VM you do not use, and it resumes at the next command.

![What an agent did on a VM](docs/images/activity.png)

## Documentation

- [Scripting and agents](docs/agents.md): test loops, Python, HTTP API, EEPROM faults
- [Engine](docs/engine.md): what changes from QEMU, and how to build it

## Development

```sh
git clone https://github.com/DxSper/cicvm && cd cicvm
pip install -e .[dev]
ruff check . && pytest
```

The tests need neither the engine nor the images.

To run the browser tests as well, install `pip install -e ".[dev,webtest]"` and run `pytest`. They use Microsoft Edge on Windows. If Edge is unavailable, install the test browser first with `python -m playwright install chromium`.

## License

[GPL-2.0-or-later](LICENSE). [NOTICE](NOTICE.md) credits the projects this one builds on. Not affiliated with BMW.
