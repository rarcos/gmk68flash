# gmk68flash

A Linux USB flashing utility for the GMK68 (36b0:3057). It writes firmware in the vendor update format (a 128-byte
`INGCHIPS` header followed by the app image), for example the P75 port's update file or a stock GMK68 firmware.
It is a single Python 3 file. Flashing through the vendor bootloader needs nothing beyond the standard library;
only the ROM-loader USB path needs `pyusb` and libusb-1.0. `swd_dump.py` backs up the whole flash over SWD (needs pyOCD and a
debug probe; a Raspberry Pi Pico works) and `swd_flash.py` writes it back. That is the recovery route that works on the GMK68:
see [RECOVERY.md](RECOVERY.md).

> **AI disclaimer.** This tool was developed with the help of AI (Anthropic's Claude), and so was this README. That includes
> decoding the vendor protocols from the firmware and the updater, writing the code, and testing on one keyboard. Read and
> understand what it does before you use it. Flashing firmware always carries some risk of leaving a keyboard unusable, and you
> use this tool at your own risk.

```
./gmk68flash.py list                       # find the keyboard (firmware / bootloader / ROM loader)
./gmk68flash.py probe                      # dump USB descriptors to gmk68_probe.json (read-only)
./gmk68flash.py bootloader                 # ask the firmware to jump to its USB bootloader, then dump its descriptors
./gmk68flash.py flash FIRMWARE.bin --dry-run   # validate the file and enter the bootloader, stop before writing
./gmk68flash.py flash FIRMWARE.bin             # flash it
./gmk68flash.py dump                       # ROM loader only: back up the whole flash (read-only)
./gmk68flash.py dump --serial /dev/ttyUSB0 # same, through the ROM loader's UART (needs its TX pin, GPIO1)
python3 swd_dump.py dump                   # back up the whole flash over SWD (read-only; works on the GMK68)
python3 swd_flash.py restore BACKUP        # write it back over SWD (app area by default)
python3 swd_flash.py write-app APP.bin      # write a firmware (e.g. QMK) over SWD
python3 swd_inspect.py FIRMWARE.elf        # where a running debug firmware is, and what it recorded (see RECOVERY.md)
python3 swd_usbtrace.py FIRMWARE.elf       # the ING916 port's USB event trace (ING916_USB_TRACE builds)
python3 via_test.py info|dump|get|set      # talk to QMK's VIA interface: keymap read, compare with the source, remap
python3 via_test.py keyscan [SECONDS]      # the GMK68 key scanner's counters, and its scan rate over SECONDS
python3 via_test.py bootloader             # jump to the vendor bootloader from the host (QMK GMK68 builds)
python3 gen_via_lighting.py VIA_JSON INFO_CONFIG_H   # write the VIA definition's lighting menu from a build
./gmk68flash.py selftest --p75 P75_APP.bin
```

Placeholders used in this file (give any path):
* `FIRMWARE.bin`: an update file to flash, with its 128-byte header, e.g. the P75 port's update file.
* `STOCK.bin`: a stock GMK68 update file, e.g. the GMK68 V102 firmware (header included).
* `P75_APP.bin`: the original P75 app image without header, optional, used only by `selftest` to check the CRC tables.
* `QMK_TREE`: a QMK checkout with the `zuoya/gmk68` keyboard, e.g. `../qmk_firmware`.
* `USERSPACE`: the VIA userspace checkout (`qmk_userspace_via`) that holds the GMK68's `via` keymap. QMK's own tree has
  no VIA keymaps; build it with `make zuoya/gmk68:via QMK_USERSPACE=USERSPACE` in `QMK_TREE`. `via_test.py dump`
  reads the keymap from there too: set `QMK_USERSPACE`.
* `VIA_JSON`: the GMK68's VIA definition for the QMK firmware, the file loaded in VIA's Design tab.
* `INFO_CONFIG_H`: the header a QMK build generates, `QMK_TREE/.build/obj_zuoya_gmk68_via/src/info_config.h` after that build.

Permissions: `sudo cp 50-gmk68flash.rules /etc/udev/rules.d/ && sudo udevadm control --reload`, then replug the keyboard.

## How it works

### Stage 1: talking to the running firmware (decoded, tested against a model of the firmware's parser)

The command channel is the same in GMK68 V102, P75 and the port. It sits on HID interface 2, which has interrupt endpoints
0x05 OUT and 0x84 IN, report ID 0x3F and vendor page 0xFF00. The tool finds it by that report descriptor. Your keyboard's stock
3057 firmware exposes the same interface. Each 63-byte report carries three layers:

```
[Transport]  AA | flags (bit7 dir: 0 = host->device) | pack# u16 (0x8000 = first and last) | len u16 | payload | BCC (XOR of bytes 1..5+len)
[CMD]        cmd | len u16 | payload | CRC16 (INGCHIPS calc_crc_16 = Modbus, high byte first)
commands     0xC0 jump to USB bootloader (payload: delay_ms u16, at most 1000)
             0xA3 reboot                 (payload: delay_ms u16, at most 1000) - NOT offered by the tool: on the GMK68 it hangs
                                         the firmware (USB stays enumerated, keys and host commands dead) until a replug
reply        AA 80 01 80 07 00 | B0 status cmd 00 00 crc16 | BCC     (status 0 = OK, E0 unsupported, E1 length, E2 CRC, E7 parameter)
```

Sources: `transport_rx` (0x02034378), `cmd_handle` (0x0202C614), `cmd_usb_send` (0x02034568) and the EP5 OUT handler in
the decompiled P75 firmware. The `selftest` command runs the tool's encoders through a Python model of those functions and
checks the CRC against the lookup tables stored in the firmware.

### Stage 2: writing flash (vendor bootloader 36b0:33FF)

After command 0xC0 the firmware jumps to the vendor bootloader at 0x02078000, which enumerates as
`36b0:33ff "RDMCTMZT" "Wireless 2.4G Dongle"`, bcdDevice 0x0107. It has one HID interface (EP 0x02 OUT / 0x81 IN, report ID 0x3F,
63 bytes) and runs the same `[Transport]` layer as the firmware. Its IAP (in-application programming) commands were decoded from
the vendor updater for the MANBUMAO M68 (V102). That tool was only analysed statically, never run.

```
0xA0 header   payload = the 128-byte update header            133-byte message -> 3 packs (56+56+21, pack# 0x8002,1,0)
0xA1 block    payload = block# u16 (0xFFFF on the last) | offset u32 | data      block size = header[0x42] = 256
0xA4 finish   payload = delay_ms u16 (updater uses 1000); then the bootloader starts the app
each pack -> one report back: a pack ACK, or after the last pack the reply  B0 status cmd len u16 .. crc16
status: 00 ok, E0 invalid cmd, E1 length, E2 CRC, E3 block number, E4 block size, E5 write offset, E6 read offset,
        E7 parameter, E8 flash operation failed, E9 condition not satisfied,
        F0..FB header checks (upgradeFlag, chipID, itemInfo, HW/SW version, check info, block info, upgrade type, encrypt,
        header CRC, load address, bin size)
```

Sources in the updater:
* `FUN_14000d570` is the jump to the bootloader (0xC0, 100 ms), the same as `gmk68flash`.
* `FUN_14000d1f0` is the IAP state machine. It sends the header, then the blocks, then the finish command.
* `FUN_14000d070` builds the blocks, and `FUN_14000c6b0`/`FUN_14000c420` split messages into packs and write them via hidapi.
* `FUN_14000c7a0` parses the replies, `FUN_14000c2d0` sets up the state, and `FUN_14000cab0` maps status codes to text.
* Timing settings come from the configuration appended to the exe: 3 retries, readAck timeout 5000 ms, device search 8000 ms, switch delay 1000 ms.

The bootloader reads the load address and size from the header itself. The port's header matches the stock V102 header in every field
except payload CRC (0x3E), block count (0x44), size (0x6E) and header CRC (0x7E).

What `flash` does:
* Validates the update file, sends 0xC0 to the firmware, and waits for the bootloader.
* Checks the bootloader's transport with two frames it must reject.
* Shows the plan. `--dry-run` stops here, before the header, because the bootloader may erase once it accepts a header.
* Asks you to type `flash`, then sends header, blocks and finish, aborting on the first non-OK status. It waits for the keyboard to come back.

There is no read-back. The bootloader protocol has no read command that the updater uses, and the bootloader checks the image CRC
from the header.

Devices that speak the INGCHIPS ISP protocol (bulk EP 0x01/0x82) are flashed with that instead. That includes the ING916 ROM loader
FFFF:FA2F, the hardware recovery route, which is entered by a boot strap on the chip, not by software. That path erases only the app area,
writes, reads every page back, and launches. `dump` reads the whole 512 KB flash through the same protocol (read-only, twice, saved only
if both reads match), over USB or, with `--serial`, over the ROM loader's UART. On the GMK68 neither works: the ROM loader's USB doesn't
enumerate on Linux, and its UART TX is on a pin no socket reaches. `swd_dump.py` reads the flash over SWD instead, while the ROM loader
holds the chip. [RECOVERY.md](RECOVERY.md) has the whole procedure.

`decode CAPTURE` still prints `[Transport]`/`[CMD]` traffic from a usbmon pcap, if you ever want to compare with a real vendor update.

**About the vendor exe.** It is the stock updater for the **36b0:3013** MANBUMAO M68. It carries the GMK68 V102 firmware (byte-identical to
the stock V102 update file) and targets only 33ff and 3013. It won't find a 3057 keyboard running its firmware, but it would flash V102
onto any keyboard already sitting in the 33ff bootloader.

Other safeguards:
* The image is validated before anything happens: header CRCs, load address 0x02027000, size below the settings area, and a plausible vector table.
  The tool shows the USB ID found inside the image and warns if it isn't 36b0:3057.
* A read-protected chip is refused, because unlocking erases the whole chip, platform included.
* You must type `flash` to confirm, unless you pass `--yes`. `--dry-run` stops before the erase.

## Status

| Part | State |
|---|---|
| Discovery, descriptor dump | Run on your keyboard (`36b0:3057 RDMCTMZT / ZUOYA GMK68`) |
| Stage 1: jump to bootloader | **Tested on your keyboard**: answered OK, re-enumerated as 36b0:33ff |
| Bootloader transport check | **Tested on your keyboard** |
| Vendor IAP (A0/A1/A4) | **Flashed your keyboard on 2026-12-05** with the P75 port's update file: header, 341 blocks and finish all OK; it came back as 36b0:3057 "PMO P75 Gaming Keyboard", VIA protocol 0x0C, 4 layers, updater channel present. On 2026-12-09 it flashed QMK too (`zuoya_gmk68_default_update.bin`, 123 blocks), entered from QMK with its `QK_BOOT` key; it came back as QMK |
| Entering the ROM loader | **Tested on your keyboard** (GPIO0 strap + RS pad), see [RECOVERY.md](RECOVERY.md) |
| ROM loader over USB (FFFF:FA2F) | **Fails on your keyboard**: never enumerates on Linux (error -71 / -32), on any port or hub |
| `dump --serial` (ROM loader UART) | Tested against a simulated ROM loader; on the GMK68 the ROM's TX (GPIO1) isn't reachable |
| `swd_dump.py` (SWD backup) | **Backed up your keyboard on 2026-12-09** with a Pico running debugprobe: 512 KB, two identical reads, app area identical to the P75 3057 image |
| `swd_flash.py` (SWD write) | **Tested on your keyboard on 2026-12-09**: scratch sector written and erased, then the whole app area rewritten from the backup; it booted and typed normally. Then QMK written the same way: it boots and types |
| `via_test.py` (QMK's VIA protocol) | **Tested on your keyboard on 2026-12-09** with QMK's `via` build: protocol 13, 4 layers, keymap identical to the source, remaps written and still there after a power cycle. `keyscan` and `bootloader` used on 2026-12-09 with the key scanner build: 750 scans/s, 13 keys at once, no overflows; the bootloader came up as 36b0:33ff |
| `gen_via_lighting.py` (VIA lighting menu) | **Used on your keyboard on 2026-12-09**: the generated menu works in the VIA app with QMK's `via` build, each effect showing only the controls it uses |
| `swd_inspect.py` (debug a running firmware) | **Used on your keyboard on 2026-12-09** with QMK's `swddebug` build: found the platform assertion that stopped QMK's first boot |
| `swd_usbtrace.py` (USB driver trace) | **Used on your keyboard on 2026-12-09** (as a scratch script, same decoding) with traced builds of QMK's `swddebug` keymap and the port's USB test: showed that the USB test's stalled first enumeration attempts never reached the driver |

To leave the bootloader without flashing, unplug and replug the keyboard. The jump uses a RAM flag, so a power cycle boots the firmware.

## Before the first real flash

* **Back up first.** The bootloader offers no read-out; `swd_dump.py` does (whole flash, platform and bootloader included), see
  [RECOVERY.md](RECOVERY.md). If the port misbehaves but still enumerates, you can get back to *a* stock firmware:
  `gmk68flash.py flash STOCK.bin`, or the vendor exe while the keyboard is in the bootloader.
* **If the port doesn't boot far enough to show up on USB, there is no software way back into the bootloader.** Recovery then needs the
  ROM loader strap and SWD, both tested on your keyboard: back up with `swd_dump.py`, write with `swd_flash.py`.
* **Don't unplug during the write.** If a block fails, the tool tells you to re-run it while the bootloader is still running.

## TODO

* **Windows version (to be worked on).** The tool is Linux-only for now: it finds the keyboard through `/sys` and talks to it
  through `/dev/hidraw*`. The protocol code (framing, CRCs, IAP messages, image checks, self-test) doesn't depend on Linux. The
  plan is a cross-platform HID backend (for example the `hidapi` Python package, which needs no driver on Windows), keeping the
  Linux hidraw path.
