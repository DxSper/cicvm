# Scripting and agents

Everything goes through one local service on `127.0.0.1:7785`. The CLI, the interface and your scripts share the same VMs, so you can watch in the interface what an agent does from its terminal.

Use different VM names for independent runs sharing the same snapshots. For completely separate installations, give each `CICVM_HOME` its own `CICVM_PORT`. When you set `CICVM_HOME`, the CLI and `Client.ensure_service()` check it against the service on the chosen port before continuing. This also protects `cicvm quit` from stopping another installation by mistake.

## Rules of the CLI

- A command returns when its effect is done. `up` waits for the display and the shell, `usb plug` for the mount.
- `cicvm sh` returns the exit status of the guest command. cicvm's own failures return 125.
- `cicvm sh` gives up after 60 seconds: `cicvm sh -t 600 ...` leaves time to a slow installer.
- The guest shell keeps its directory and variables between commands. `exit` starts a new one.
- `cicvm test` tries everything an installer needs on a disposable VM and returns 0 on success. It also starts a fresh VM from the test snapshot and checks a file in guest memory and the display. `--quick` leaves out the reboot.
- Quote the whole guest command. Git Bash rewrites an argument that starts with `/`: start it with `//`.
- `cicvm wait` returns 1 when nothing matched in time.
- `--json` before the command prints one JSON value per result. On a service error, the object includes `error`, `http_status`, `status` (125) and any partial guest output in `output`. Diagnostics still go to standard error.
- `cicvm --json setup DIR` returns a single report with `ready` and `problems`, even when it first downloads the engine.
- `cicvm setup DIR --engine-zip FILE` installs the engine from a local release ZIP. Setup checks the list of files, their sizes and their SHA-256 digests against the Python package before replacing the installed files. It never falls back to a download. Use `--offline` without a ZIP to require an already installed matching engine.
- `cicvm --json doctor --offline` checks the local installation without using a service or port. For an installed engine, `engine_changes` lists files missing from the bundle or differing from the package manifest. An empty list means the files match. A missing executable is reported in `problems`. Run `cicvm setup` to repair the installation.
- `cicvm doctor` also checks that the service and client versions agree. A custom engine outside the installation directory is checked for presence and nonzero size. Setup never replaces it.
- `CICVM_VM` selects the VM and `CICVM_AGENT` names you in the activity log. An agent name fits in the `X-Agent` HTTP header with up to 40 printable Latin-1 characters.
- Commands launched together on the same home and port share one service startup. `cicvm quit` stops every VM and waits for the standalone service to exit and release its port and log file.
- One operation runs at a time on each VM; others wait up to 30 seconds. Give each agent its own VM.
- `cicvm pause` freezes a VM and its clock. Reading the log, display or trip values leaves it paused. Sending controls or changing the trip resumes it.

## A test loop

```sh
export CICVM_VM=agent-1 CICVM_AGENT=agent-1

cicvm up
cicvm snap save clean

stick=$(cicvm usb plug ./stick)         # prints the mount point
cicvm sh "ksh $stick/run.sh"            # exit status of the script
status=$?
cicvm log -g 'Error|SIGSEGV'
cicvm usb unplug
cicvm usb get result.txt                # what the CIC wrote on the stick

cicvm snap load clean                   # next run starts from the same state
exit $status
```

Unplug the stick, network adapter and phone before `snap save` or `snap load`. A snapshot restores memory, CPU, devices, flash, hard disk and EEPROM. All VMs share snapshots. A different engine, firmware or set of simulated car devices requires new snapshots. `cicvm snap prune` removes the old pairs.

Start another VM from the saved state with `cicvm -n second up --snapshot clean`. This reads only `clean`, even if `ready` is missing. A missing or damaged snapshot fails the start. If the VM is already running or paused, the command leaves it alone. Use `snap load` to replace a running VM's state. In the web interface the snapshot button reads **Start** when the VM is off and **Restore** when it is running.

`cicvm snap verify clean` checks the saved files without starting or resuming a VM. In Python, call `vm.verify_snapshot("clean")`. A damaged pair fails before the engine reads it.

- Use `cicvm --json snap verify --all` to check every entry in `snap ls`. It returns an array, includes an `error` field for each failed check and exits with 125 if any failed.
- Before removing snapshots from older setups, preview the exact files and total size with `cicvm snap prune --dry-run`.
- Use `cicvm setup DIR` to change the installed firmware. Identical images keep their installed dates and snapshots. Before replacing images, setup remembers their sizes, dates and a combined checksum in `.cicvm-firmware.json` in the installed firmware folder. When a later pair has the same sizes and dates, cicvm checks the bytes to select the right snapshot folder. Keep the history file when moving your installation. Manually replacing files bypasses this record.
- Back up the `.snap` and `.json` files together. From 1.14.2, a SHA-256 checksum covers both the machine state and the metadata. A copy can have a different modification time.
- Older snapshots get a layout and metadata check only. Preserve the modification time of 1.14.1 snapshots. Load one and save under a new name to add a checksum.
- If an interrupted save left a matching `.json.bak`, verification reports that it used the backup. Load the snapshot and save under a new name before removing the old files.

## Copying files

```console
$ cicvm push build/app /mnt/hbuser/app
$ cicvm sh /mnt/hbuser/app
$ cicvm pull /mnt/hbuser/results
C:\work\results
```

`push` and `pull` copy one file or one folder. As with `cp`, a target that is a folder receives the copy inside it. The network, a stick or a phone may stay plugged in.

Short transfers use the serial port and a compressed tar archive. The CIC checks an upload before extracting it. The PC checks a download before writing it to its destination. Larger transfers and firmware without gzip use a temporary USB disk. The transfer method is selected automatically.

- Names keep their case and accents, up to what your computer accepts. From Windows, every file arrives executable.
- `pull` copies what links point to.
- `/tmp` is in memory and holds no folders: copy its files one by one.
- In Git Bash, start the paths of the CIC with `//`: it rewrites `/mnt/hbuser`.
- To test an installer, use a stick: it is what the car will see.
- Quote Windows image paths containing spaces. On Windows, cicvm uses the short file name for an image with accents if the engine needs it. If that volume has no short names, use a folder or an ASCII path.
- `usb plug --usb0` refuses to replace an existing file or live link. Unplug removes the temporary link only if it still points at that stick.
- Building a stick streams the folder to disk and replaces the image only after the copy succeeds. A failed mount leaves the last unplugged stick available to `usb get`.
- Empty parts of generated images use sparse storage where supported. The CIC still sees the full capacity. Leave room on the host for the data the CIC will write.

## What did my installer change?

```console
$ cicvm snap load clean
$ cicvm install ./stick
installed
+ /mnt/HBpersistence/app/start.sh
~ /mnt/HBpersistence/normal/settings
~ eeprom 0x0120-0x0127
```

`install` plugs the folder as a stick, also reachable as `/fs/usb0`, runs `install.sh` or the script you name with `ksh`, unplugs the stick and lists what changed. It returns the status of the script. The path of the stick is its first argument.

`changes` compares the flash, the hard disk and the EEPROM with the last snapshot saved or loaded, also after a `reboot`. The CIC writes some files of its own. A file counts as changed when its size, mode or date differs. The CIC gives dates to the minute, so a rewrite of the same size within the same minute is not seen.

## Waiting for the log without missing a line

`wait` only sees lines written after it starts. To catch something an action triggers, note the offset first:

```sh
offset=$(cicvm --json log -l 1 | jq .offset)
cicvm key menu
cicvm wait 'pattern' --from $offset -t 30
```

## A script for the display

`cicvm play FILE` runs a UTF-8 file of cicvm commands in order. It stops at the first failure, reports the VM and line number on standard error and returns the failing step's exit status.

```
# open the menu and check that it looks as before
key menu
wait 'pattern' -t 5
sleep 1
expect menu.png --region 0,80,800,340 --tolerance 12
sh 'test -f /mnt/HBpersistence/app/start.sh'
```

- `sleep` is the only extra word. `#` starts a comment.
- A script can start with `up` even when the VM does not exist yet. Each VM has its own log position. A `wait` sees lines since the previous `wait` on that VM or the start of the script. After `reboot` or `down` it searches that VM's new log from the beginning.
- `cicvm play --check FILE` checks every line offline, including VM names, regular expressions, numeric limits and EEPROM ranges. Use `cicvm --json play --check FILE` for the step count and the list of VM names. Files used by individual commands and the state of each VM are checked at execution time.
- `cicvm play -` reads the script from standard input. The same syntax check runs before the first command.
- `expect` waits up to 10 seconds for the display to look like a picture taken by `shot`. Use `-t 0` for one comparison. A `--region X,Y,W,H` must fit inside both pictures. Pictures that move, such as a highlight fading in, need some `--tolerance`.
- `expect` skips the transfer and comparison while the picture stays unchanged. In Python, use `png, tag = vm.screenshot_if_changed()`, then `png, tag = vm.screenshot_if_changed(tag)` on each poll. An unchanged frame returns `None` for `png`. HTTP clients can pass the previous `ETag` as `If-None-Match` on `GET /api/vms/{name}/screen.png` to receive HTTP 304.

### Compare two VMs

Save these lines as `pair.txt` and run `cicvm -n left --agent lead play pair.txt`. A leading `-n` or `--agent` applies only to its own line. The final `shot` uses `left` and `lead` again.

```text
up
-n right up
car --range 230
-n right --agent helper car --range 640
-n right key menu
key menu
sleep 2
-n right shot right.png
shot left.png
```

### Time a script

`cicvm -n left --agent lead play pair.txt --report run.jsonl` creates a new UTF-8 file. If it already exists, the script does nothing. Each line is a JSON object written as the step finishes, including the first failed step. The example below shows a possible result for line 4.

```json
{"line": 4, "command": "car", "vm": "right", "agent": "helper", "ms": 8, "status": 0}
```

`ms` measures the step itself in milliseconds. `status` is its exit code. For `sleep` both `vm` and `agent` are null. The report omits command arguments and guest output. Use `--json` before `play` to capture the normal command results separately.

### Inspect a failure

`cicvm capture cicvm-artifacts` saves the current screen, log tail and status together without sending input or resuming a paused VM. Each capture gets a new directory. If a part is unavailable, the command keeps the other files, explains what is missing and exits with 125.

To collect these files automatically on the first failed script step, run

```sh
cicvm play pair.txt --report run.jsonl --on-failure cicvm-artifacts
```

Only the VM running that step is read. An error saving the files leaves the script's original exit code intact. The files are local and optional. Check the screen and log for personal information before sharing them.

| File | Contents |
| --- | --- |
| `screen.png` | The current display |
| `log.txt` | The last 64 KiB of the guest log, converted to UTF-8 |
| `status.json` | The VM name, time, available state and any capture errors |

## From Python

```python
from cicvm.client import Client

vm = Client("agent-1", agent="agent-1")
vm.ensure_service()
vm.start()
output, status = vm.run("pidin info")
vm.press("menu")
open("screen.png", "wb").write(vm.screenshot())
folder = vm.capture("cicvm-artifacts", "after opening the menu")
```

With pytest, the `cicvm` fixture gives each test a VM of its own, and stops it afterwards:

```python
def test_installer(cicvm):
    cicvm.plug("dist/installer")
    assert cicvm.wait("installed", start=0, timeout=300)[0]
```

`pytest --cicvm-snapshot clean` starts every test directly from that snapshot, just like `vm.start(snapshot="clean")` in Python. The HTTP equivalent is `POST /api/vms/{name}/snapshots/{snapshot}/start`.

`pytest --cicvm-artifacts cicvm-artifacts` takes the same [failure files](#inspect-a-failure) before cleanup on a test or setup failure. Passing tests leave no files. The fixture still tries to stop the VM after a failed start. A failed stop is reported as a teardown error unless the VM is already gone.

Any other language can use the HTTP API. Its reference is on <http://127.0.0.1:7785/docs>.

The VM status includes a `run_id` for the current launch and the current `trip` when ready. Clients that queue commands can send that ID in the `X-Cicvm-Run` header with `POST /api/vms/{name}/input`, `POST /api/vms/{name}/car` and `POST /api/vms/{name}/run`. After a restart or replacement, stale commands are rejected with HTTP 409. The browser does this automatically.

The WebSocket at `/api/stream?vm=default` sends JPEG frames as binary messages and status and log updates as JSON. Add `&compact=true` to receive the latest 100 activity entries on connection and whenever they change. Keep the previous list when a status message omits `activity`. An explicit empty list clears it. Without this option, every status message includes the list.

## The guest

- The shell is a root `ksh`. It keeps its directory and variables between commands.
- QNX on the CIC has few tools: no `wc`, `sed`, `printf` or `date`. Use `ksh` built-ins.
- A plugged folder becomes a FAT16 image. The CIC writes to the image, never to your folder.
- `usb plug --usb0` makes the stick reachable as `/fs/usb0` too, its path in the car.

## The car

cicvm plays the rest of the car on the CIC's MOST network: the iDrive controller, the panel with the volume knob, the steering wheel, the instrument cluster, and the vehicle with its ignition on. The CIC's own programs find these devices and listen to them, as in the car.

```console
$ cicvm turn 2
$ cicvm key push
$ cicvm volume 3
$ cicvm key power
```

`power` is a press on the volume knob: it mutes the CIC, and a second press brings it back.

The CIC also gets the time of your computer, and the values of its on-board computer:

```console
$ cicvm car --speed 50 --range 432
speed          50 km/h
range          432 km
consumption    7.5 l/100 km
average speed  50 km/h
```

### Messages of a real car

The CIC of a car writes every message to its TCP port 7331. Record them, then play them to a VM with the same timing:

```console
$ cicvm record 169.254.10.20 drive.log
$ cicvm replay drive.log
$ cicvm mirror 169.254.10.20
```

`mirror` plays them live instead. The CIC sends them in bursts, so the VM can be 10 seconds late. Neither command sends anything to the car. They were tested on the CIC of another VM, not yet on a car.

- Only the devices listed below are played, and `record` keeps no other: nothing of the telephone, such as names, is in the file unless you add `--all`.
- The last values stay after a replay, also a switched off ignition. This switches it on: `cicvm most 05:00 220 00 00 01 01 00 00 01 00`.
- As any command, a message resumes a paused VM.

### Other messages

`cicvm most` sends any other status message. It takes the sender, the function and the data, all in hexadecimal. This is the steering wheel, one step louder:

```console
$ cicvm most 15:02 401 00 00 02 01
```

`cicvm listen` prints what the CIC and the car tell each other, or only what concerns one device. Here is a turn of the knob:

```console
$ cicvm listen E5:01
01:00:21.771 -> CIC  E5:01 C10 status 01 1d 1a 10 04 1e 00
```

- The network has the senders `05:00` (vehicle), `E0:00` (instrument cluster), `15:0C` (panel), `15:02` (steering wheel) and `E5:01` (iDrive). The CIC ignores messages from others.
- The VM keeps the last message of the vehicle and of the cluster for programs that subscribe later.
- These messages also reach the programs that read `/dev/ipc/ioc/ch4`, such as those that take the iDrive knob from the HMI.
- The VM has no amplifier. The CIC handles the volume, but nothing plays sound.

## Hard disk

A VM has a 128 MB hard disk, with the partitions the CIC expects and nothing on them. `/mnt/hbuser`, `/mnt/hbmedia` and `/mnt/hbdebug` can be written to. The CIC mounts `/mnt/hbdata` and `/mnt/hbcddb` read-only: `mount -uw /mnt/hbdata` changes that until the next boot.

`/mnt/hbnavi` is not mounted. The navigation starts when it is, crashes without its maps, and the CIC then restarts.

## Network

`cicvm net plug` plugs the USB Ethernet adapter that the CIC has a driver for, an ASIX AX88172, and sets its address:

```console
$ cicvm net plug -p 23 -p 8000:80
en0 10.0.2.15
127.0.0.1:55610 -> 23
127.0.0.1:8000 -> 80
```

- The network is private to the VM. The CIC reaches neither your computer nor the internet.
- `-p` opens one TCP port of the CIC on `127.0.0.1`, so every program on your computer can use it. Without a first number, a free port is chosen. For 21 and 23, cicvm starts the CIC's own FTP and Telnet servers, which ask for its root password.
- FTP logs in, but cannot transfer files: it needs more ports, chosen as it runs. Use a USB stick.
- `snap save`, `snap load` and `reboot` need the adapter unplugged.

## Android phone

`cicvm phone plug` plugs a phone that has the accessory mode (AOA 2), which head units use for Android Auto. Your program on the CIC finds `18d1:4ee1`, asks for the accessory mode, and gets `18d1:2d00` with two bulk endpoints, at 480 Mb/s.

A TCP server plays the application of the phone. It gets one connection for each accessory session, when the CIC sends its first bytes:

```console
$ cicvm phone plug --to 6000
127.0.0.1:6000 waiting for the CIC
```

Without `--to`, the server is `127.0.0.1:5277`: the head unit server of Android Auto, on a real phone. Start it from the developer settings of Android Auto, then run `adb forward tcp:5277 tcp:5277`.

- `phone show` tells whether the application answered.
- Once in accessory mode, the phone stays in it until it is unplugged, as a real one does.
- `snap save`, `snap load` and `reboot` need the phone unplugged.

## Video decoder

The CIC has a DM642 chip that decodes video, for DVDs and Android Auto. The engine plays its part for the driver of the CIC, which starts it as usual (`/dev/dspipc/dm642.0`), and hands over the H.264 stream. cicvm decodes it and gives the pictures back, so they reach the display the way they do in the car.

```console
$ cicvm video drive.h264
drive.h264
```

- `video` waits for the first picture (`-t`, 60 s), then records until the program stops the playback or Ctrl+C. The file opens in ffmpeg or VLC.
- A recording that starts in the middle of a playback goes back to the last key picture, so it always decodes.
- The Video panel of the interface shows the same stream live, whether or not the CIC displays it.
- The CIC displays it once `dev-videoctrl` runs with the DSP as its source and the layer manager shows the video layer, displayable 28. `cicvm shot` then includes it. Nothing starts `dev-videoctrl` in an idle CIC.
- A picture must be one NAL unit: streams that cut pictures into several slices are not supported.
- Each buffer is taken at once: the timing of the real chip, its audio and its MPEG-2 decoder are not reproduced.

To show it from a program of yours:

1. Start `/usr/bin/dev-videoctrl -v -c /etc/videoctrl-L6.cfg`.
2. Send these `devctl` commands to `/dev/videoctrl`. Input 1 is the capture unit, and its source 1 the DSP.

   | Command | Content, 32-bit integers | |
   | --- | --- | --- |
   | `0x80080501` | 1, 1 | source |
   | `0x80140509` | 1, 0, 0, 799, 479 | input viewport |
   | `0x8008050b` | 1, 1 | capture on |
   | `0x80040507` | 0 | apply the commands above |

3. Call `lmgrShowDisplayables({28}, 1, 0)` of the layer manager's client library, after `lmgrComponentConnect()`. Show 256 to get the menu back.

### CarPlay

[bmw-cic-mmi](https://github.com/wdijahah/bmw-cic-mmi) brings CarPlay to the CIC with a DSP firmware of its own, which writes the pictures to the video memory instead of the capture unit. The engine recognizes that firmware when `dspload` loads it, and does the same: the pictures reach the display at their full 1280x480.

- Copy the plugin's `CPL` folder to `/mnt/hbdebug/cpl`. If it has an `h264blob_SIZE.bin` for the size of your CIC's `dvd_dm642.bin`, that file must take the name `h264blob.bin`. Then run `dspload patch FILE` and `dspload on FILE` as its installer does. A `cicvm reboot` brings the original firmware back.
- This was tested with the plugin's own video code and a recorded stream. No iPhone session has been tried.
- The clock block that the firmware also writes is not emulated.

## EEPROM

`cicvm eeprom save chip.bin` copies the 8 KB of the EEPROM to a file, and `cicvm eeprom load chip.bin` puts them back.

`cicvm eeprom arm` makes the guest's next writes fail, to test code that must survive it:

| Fault | Effect |
| --- | --- |
| `fail_next` | the next write is refused |
| `fail` | every write is refused |
| `"fail_addr 0x100 0x1ff"` | writes that touch this range are refused |
| `"trunc 4"` | only the first 4 bytes are stored |
| `drop` | with one of the above: the write is acknowledged, but not stored |

`"fail_next => fail"` changes the fault once the first one has happened: here, one refused write, then all of them. `cicvm eeprom trace` lists the accesses since the last `arm`.
