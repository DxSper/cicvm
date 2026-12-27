# Scripting and agents

Everything goes through one local service on `127.0.0.1:7785`. The CLI, the interface and your scripts share the same VMs, so you can watch in the interface what an agent does from its terminal.

## Rules of the CLI

- A command returns when its effect is done. `up` waits for the display and the shell, `usb plug` for the mount.
- `cicvm sh` returns the exit status of the guest command. cicvm's own failures return 125.
- Quote the whole guest command: Git Bash rewrites a separate `/path` argument.
- `cicvm wait` returns 1 when nothing matched in time.
- `--json`, before the command, prints JSON.
- `CICVM_VM` selects the VM and `CICVM_AGENT` names you in the activity log.
- One operation runs at a time on each VM; others wait up to 30 seconds. Give each agent its own VM.
- `cicvm pause` freezes a VM and its clock, and it then uses no processor. Any operation on it, `resume` included, lets it run again. Reading the log or the display does not.

## A test loop

```sh
export CICVM_VM=agent-1 CICVM_AGENT=agent-1

cicvm up
cicvm snap save clean

cicvm usb plug ./stick                  # prints the mount point
cicvm sh "ksh /mnt/umass00100t6/run.sh" # exit status of the script
cicvm log -g 'Error|SIGSEGV'
cicvm usb unplug
cicvm usb get result.txt                # what the CIC wrote on the stick

cicvm snap load clean                   # next run starts from the same state
```

`snap load` restores memory, CPU, devices, flash and EEPROM. Snapshots are shared by all VMs. They belong to one engine and firmware: with another, take them again. `cicvm snap prune` then deletes the old ones.

## What did my installer change?

```sh
cicvm snap load clean
cicvm sh "ksh /mnt/umass00100t6/install.sh"
cicvm changes
```

```
+ /mnt/HBpersistence/app/start.sh
~ /mnt/HBpersistence/normal/settings
~ eeprom 0x0120-0x0127
```

`changes` compares the flash and the EEPROM with the last snapshot saved or loaded, also after a `reboot`. The CIC writes some files of its own. A file counts as changed when its size, mode or date differs. The CIC gives dates to the minute, so a rewrite of the same size within the same minute is not seen.

## Waiting for the log without missing a line

`wait` only sees lines written after it starts. To catch something an action triggers, note the offset first:

```sh
offset=$(cicvm --json log -l 1 | jq .offset)
cicvm key menu
cicvm wait 'pattern' --from $offset -t 30
```

## From Python

```python
from cicvm.client import Client

vm = Client("agent-1", agent="agent-1")
vm.ensure_service()
vm.start()
output, status = vm.run("pidin info")
vm.press("menu")
open("screen.png", "wb").write(vm.screenshot())
```

Any other language can use the HTTP API. Its reference is on <http://127.0.0.1:7785/docs>.

## The guest

- The shell is a root `ksh`. It keeps its directory and variables between commands.
- QNX on the CIC has few tools: no `wc`, `sed`, `printf` or `date`. Use `ksh` built-ins.
- A plugged folder becomes a FAT16 image. The CIC writes to the image, never to your folder.
- `usb plug --usb0` makes the stick reachable as `/fs/usb0` too, its path in the car.

## EEPROM faults

`cicvm eeprom arm` makes the guest's next writes fail, to test code that must survive it:

| Fault | Effect |
| --- | --- |
| `fail_next` | the next write is refused |
| `fail` | every write is refused |
| `"fail_addr 0x100 0x1ff"` | writes that touch this range are refused |
| `"trunc 4"` | only the first 4 bytes are stored |
| `drop` | with one of the above: the write is acknowledged, but not stored |

`"fail_next => fail"` changes the fault once the first one has happened: here, one refused write, then all of them. `cicvm eeprom trace` lists the accesses since the last `arm`.
