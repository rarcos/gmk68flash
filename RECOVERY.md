# Recovering a GMK68 that doesn't boot

The vendor USB bootloader (36b0:33ff) can only be entered from a running firmware. If a firmware dies before it shows up on USB,
the way back is the ING916's **ROM loader** (a download mode in the chip's mask ROM) together with **SWD**. The ROM loader needs a
strap at reset and nothing else. While it runs, the chip runs no firmware, and its SWD pins are free for a debug probe.

> **Status (2026-12-09), tested on one GMK68 (36b0:3057, running the P75 port):**
> * **Works, the whole recovery path:**
>   * entering the ROM loader (strap + reset pad);
>   * **reading the whole flash over SWD** with a Raspberry Pi Pico as the probe: two reads matched, and the app area was
>     byte-identical to the firmware known to be on the keyboard;
>   * **writing it over SWD**: a scratch sector was written and erased, then the whole app area (66 sectors) was erased and
>     rewritten from the backup, and the keyboard booted and typed normally from it.
> * **Doesn't work:** the ROM loader's own USB mode (FFFF:FA2F) never enumerates on Linux, and its UART is not on any pin the switch
>   sockets reach. `gmk68flash.py dump` (USB or `--serial`) can't be used on this board.

## How the ROM loader is entered (INGCHIPS documentation)

* The ING916 has no dedicated boot pin; it uses **GPIO0**. "ING918 具备专门的 Boot 引脚。ING916 复用 GPIO0。"
  ([user guide, downloader chapter](https://ingchips.github.io/user_guide_cn/core-tools.html))
* If **GPIO0 is high when the chip leaves reset**, the ROM enters download mode. If **GPIO15 is also high**, it enables USB as well
  as UART; with only GPIO0 high it listens on UART only, and nothing shows up on USB.
  ([DB682AC1A core board manual](https://ingchips.github.io/docs/getting-started/dev_board_91682/))
* On that dev board, **GPIO3 is SWD CLK and GPIO4 is SWD DIO after reset**. Confirmed on the GMK68: SWD answers on those pins while the
  ROM loader runs.

## Where everything is on the GMK68

The stock firmware's column pin table (V102 at 0x02043D16) puts the strap and SWD pins on **keyboard matrix columns**. A column wire
runs to one contact of every switch socket in that column, so all of them can be reached from the sockets without soldering.

| Chip pin | Role | Matrix column | Keys in that column (ANSI) | Check: 3.3 V through 1 kΩ on the contact, keyboard running, types |
|---|---|---|---|---|
| GPIO0 | boot strap | 4 | **4, R, F, C** | 4 r f c |
| GPIO15 | USB in the ROM loader (optional, see below) | 13 | **Backspace, \\, Enter, Right Shift**, Right Ctrl | Backspace \\ Enter + RShift/RCtrl |
| GPIO3 | SWD CLK | 15 | **Up, Down** | Up Down |
| GPIO4 | SWD DIO | 14 | **Left** | Left |

Pads on the PCB:
* **RS**: the chip's reset. Touching it to GND reboots the keyboard.
* **3.3V**: the 3.3 V supply, used for the straps.

**Each socket has two contacts; only one is the column wire.** The other one goes to a diode, and a strap there does nothing. A voltage
reading at the contact you are feeding can't tell them apart. Use the typing check above instead. While the keyboard runs normally, a
column held high reads as every key in that column pressed, so the right contact makes the keyboard type those keys. Do the check in an
empty text editor: the Backspace column also sends Backspace and Enter. On the first try, the wire under "4" turned out to be on the
3/E/D/X column (GPIO22), and the ROM loader never started.

## What you need

* A multimeter, two 1 kΩ resistors (330 Ω–4.7 kΩ works) and jumper wires.
* A **Raspberry Pi Pico** (RP2040; a Pico 2 works too) as the SWD probe, or any CMSIS-DAP probe or J-Link.
* [pyOCD](https://pyocd.io) (`pip install pyocd`), plus `swd_dump.py` (read) and `swd_flash.py` (write) from this repository.

## Procedure

### 1. Set up the Pico as an SWD probe (once)

1. Download `debugprobe_on_pico.uf2` (or `debugprobe_on_pico2.uf2` for a Pico 2) from the official
   [debugprobe releases](https://github.com/raspberrypi/debugprobe/releases). Tested with v2.3.1.
2. Hold BOOTSEL while plugging in the Pico, then copy the `.uf2` onto the `RPI-RP2` drive that appears. This replaces the Pico's
   program; BOOTSEL brings it back any time.
3. Permissions: `sudo cp 50-debugprobe.rules /etc/udev/rules.d/ && sudo udevadm control --reload`, then replug the Pico.
4. `pyocd list` should show "Raspberry Pi Debugprobe on Pico (CMSIS-DAP)".

### 2. Wire it (keyboard and Pico each on their own USB cable)

| Pico pin (side pins, **not** the 3-pin header at the end) | Keyboard |
|---|---|
| GP2 (pin 4): SWCLK | GPIO3 contact, Up/Down column |
| GP3 (pin 5): SWDIO | GPIO4 contact, Left column |
| GND (pin 3) | GND |

No resistors on these, and don't connect the Pico's 3.3V or VSYS. The 3-pin SWCLK/GND/SWDIO header at the end of the Pico is the
Pico's *own* debug port, an input. The probe signals come out on GP2/GP3.

### 3. Make sure a reset really resets the chip

Unplug the **battery** inside the keyboard. With the battery connected, plugging in USB may not reset the chip. The **RS** pad avoids
the question altogether: it resets the chip whatever powers it.

### 4. Enter the ROM loader

1. Keyboard plugged in. Connect the GPIO0 contact (one that types 4/r/f/c) to the **3.3V** pad through a 1 kΩ resistor. Optionally do
   the same for the GPIO15 contact (Backspace column).
2. Touch **RS** to GND for half a second and release it.
3. The keyboard disappears from USB. With GPIO15 also strapped, the ROM loader shows up as a USB device that fails to enumerate
   (`device descriptor read/64, error -71` in `journalctl -k`). That is a handy confirmation that the ROM loader is running. Without
   the GPIO15 strap, nothing shows up on USB.

The straps take their 3.3 V from the keyboard itself. While they are connected, **every** power-up or reset enters the ROM loader, and
the keyboard looks dead. Remove them and replug to boot normally.

### 5. Read the flash (read-only)

```sh
python3 swd_dump.py check    # identifies the chip, reads a few bytes; expect CPUID 0x410FC241 and a valid app vector table
python3 swd_dump.py dump     # whole 512 KB, read twice, saved only if both reads match
```

`swd_dump.py` attaches without halting or resetting the core, and only reads memory. With `--halt` it halts the core first and
leaves it halted, so the ROM loader can't do anything in the middle of the read; replug the keyboard afterwards. Measured on the GMK68: DP IDR 0x2BA01477, CPUID
0x410FC241 (Cortex-M4), 512 KB read twice in 17 s at 1 MHz. The dump holds the platform, settings and vendor bootloader too, which no
update file contains. Keep it safe.

Then remove every wire and replug the keyboard. Don't leave the Pico connected during normal use: its pins are on the Up/Down and Left
columns.

### 6. Write or restore over SWD

There is no ING916 pack in pyOCD's pack index, so `swd_flash.py` uses the chip's own mask-ROM flash routines (the ones the INGCHIPS SDK's
`BSP/eflash.c` calls). It halts the core in the ROM loader and copies each 4 KB sector into RAM. Then it calls ROM
`program_flash(dest, buf, size)` (0x00003B9B), with the return address on a BKPT instruction in RAM. The routine erases and programs
the sector, and the tool reads it back after ROM `DCacheFlush`. The four routine addresses were checked against this chip's ROM:
each is a function entry.

```sh
python3 swd_flash.py check                       # halts the core, calls a read-only ROM routine; writes nothing
python3 swd_flash.py scratch-test                # writes a pattern to the unused, erased sector 0x02060000, erases it again
python3 swd_flash.py restore BACKUP              # rewrites app sectors that differ from a swd_dump.py backup
python3 swd_flash.py restore BACKUP --regions app,settings
python3 swd_flash.py write-app FIRMWARE.bin      # an app image, or an update file (its 128-byte header is stripped)
```

Each write asks you to type `write`. It verifies every sector, stops at the first mismatch, and refuses the boot-info,
platform and bootloader regions without `--allow-system`.

Before writing, the tool checks that the core is idling in the ROM loader (mask-ROM code, thread mode). On the GMK68 it
sometimes isn't: it has been found in a HardFault (PC 0x9C1800C0) and inside an interrupt handler (exception 47). In that case
the tool resets the chip over SWD (SYSRESETREQ), which reruns the ROM boot with the straps still on, and checks again. Every
write on 2026-12-09 after such a reset verified.

The core is left halted afterwards. Remove the straps and the Pico wires, then replug the keyboard.

Measured on the GMK68: flash status register 0x0200 (no write protection), about 280 ms per sector, 66 sectors (the whole
app area) in about 20 s.

Keep the jumper wires short and firmly seated. Twice, a read after a long session failed with `No ACK` until the wires were redone. Reads
are done twice and writes verified, so a bad link stops the tool instead of corrupting anything.

**`No ACK` / `Target not detected` every time**, even straight after entering the ROM loader: check the Pico for a short. On
2026-12-09 a solder bridge between pin 3 (GND) and pin 4 (GP2, SWCLK) on the Pico's header held the clock low; nothing
answered until the header was resoldered. With everything unplugged, pins 3, 4 and 5 must not beep to each other.

### 7. Debug a firmware that doesn't start

Build QMK's `swddebug` keymap (`make zuoya/gmk68:swddebug`): it leaves GPIO3/4 out of the matrix, so SWD keeps working while it
runs, and on any failure it records what happened in `ing916_crash` and stops. Write it with `write-app`, remove only the straps
(keep the Pico wired), replug the keyboard, then:

```sh
python3 swd_inspect.py path/to/zuoya_gmk68_swddebug.elf   # registers with source lines, ing916_crash, QMK's matrix
```

This found the cause of QMK's first failed boot on the GMK68 (a platform assertion in the port's early allocator) in one run.
It also shows when a firmware has left for the vendor bootloader (PC in 0x02078000-0x0207FFFF), the NVIC state, and
`gmk68_boot_jump_step` from QMK's `bootloader_jump()`.

Reading a running keyboard is safe with QMK from qmk_firmware's `gmk68` branch after 2026-12-09 (the fix below). With an
older build, every pyOCD session that ends with the core running freezes the keyboard: pyOCD writes `DEMCR = 0` when it
detaches, which stops the DWT cycle counter, and the old matrix scan waited on that counter after each column. The
keyboard stays on USB and the firmware looks alive under the debugger (attaching sets `DEMCR.TRCENA` again, so it moves
on while connected), but keys come out only while a debugger is attached. Replug to recover. The GND wire is needed: SWD
didn't connect at all through the USB ground alone.

Don't count on reading RAM after an RS reset to find out what a dead firmware was doing: on the GMK68,
0x20006000-0x2000DFFF comes back random and the ROM clears 0x20002000-0x20005FFF. Debug the failure live with the
`swddebug` build instead.

## What didn't work, and why

* **ROM loader over USB.**
  * **What happens:** with GPIO0 and GPIO15 high, the ROM loader connects to USB, but Linux can't enumerate it. Directly on a
    port it fails with `device descriptor read/64, error -71` and `device not accepting address`. Through a USB 2.0 hub, the
    64-byte descriptor read is stalled (`error -32`).
  * **What was tried, all failing the same way:** other ports, a hub, the kernel's old enumeration scheme
    (`usbcore.old_scheme_first`), and a re-enumeration on the same port.
  * The device's clock is fine: a stall is a valid USB reply. The ROM's USB code just doesn't answer standard enumeration
    here.
* **ROM loader over UART (`gmk68flash.py dump --serial`).**
  * **Expected:** with only GPIO0 high the ROM should send `UartBurnStart916` at 115200 baud.
  * **What happened:** nothing arrived on GPIO2 or GPIO3, including with the ROM loader confirmed running.
  * **Why:** the dev board's pin table gives the ROM's UART as TX = **GPIO1**, RX = GPIO2. GPIO1 is a column without switches on the
    GMK68, so no socket reaches it.
  * **The code still works:** `dump --serial` was tested against a simulated ROM loader, and works wherever GPIO1 can be wired.
