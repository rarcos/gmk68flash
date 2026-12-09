# Recovering a GMK68 that doesn't boot

The vendor USB bootloader (36b0:33ff) can only be entered from a running firmware. If a firmware dies before it shows up on USB,
the only ways back are the ING916's **ROM loader** (a USB download mode in the chip's mask ROM, FFFF:FA2F) and **SWD**.
The ROM loader needs a strap at power-up and nothing else, so set it up and test it **before** flashing anything experimental.

> **Status: nothing on this page has been tried on a GMK68.** The strap pins come from INGCHIPS's documentation and dev board,
> and their location on the keyboard comes from the stock firmware's matrix pin table. Test the procedure on purpose, with a
> working keyboard, while you still have one.

## How the ROM loader is entered (INGCHIPS documentation)

* The ING916 has no dedicated boot pin; it uses **GPIO0**. "ING918 具备专门的 Boot 引脚。ING916 复用 GPIO0。"
  ([user guide, downloader chapter](https://ingchips.github.io/user_guide_cn/core-tools.html))
* If **GPIO0 is high when the chip leaves reset**, the ROM enters download mode. If **GPIO15 is also high**, the ROM enables USB as
  well as UART; with only GPIO0 high it listens on UART only, and nothing shows up on USB.
  ([DB682AC1A core board manual](https://ingchips.github.io/docs/getting-started/dev_board_91682/): "从复位状态退出时，如果此管脚和 IO0
  同为高电平，进入 USB + 串口下载模式")
* On that dev board, **GPIO3 is SWD CLK and GPIO4 is SWD DIO after reset**. The manual doesn't say whether that is the chip's default or
  the board's wiring.

## Where the straps are on the GMK68

The stock firmware's column pin table (V102 at 0x02043D16, the P75 port's copy at 0x0203C3D0) puts all four of those pins on
**keyboard matrix columns**. A column net runs to one pin of every switch in that column, so it can be reached from the switch
sockets without soldering to the chip.

| Chip pin | Role | Matrix column | Keys in that column (ANSI layout) |
|---|---|---|---|
| GPIO0 | boot strap (download mode) | 4 | **4, R, F, C** |
| GPIO15 | USB in download mode | 13 | **Backspace, \\, Enter, Right Shift**, 7th key of the bottom row |
| GPIO3 | SWD CLK (on the dev board) | 15 | **Up, Down** |
| GPIO4 | SWD DIO (on the dev board) | 14 | **Left** |

Columns are inputs in the stock firmware, and the ChibiOS port leaves them alone, so holding one high doesn't fight a driven output.
Never touch the **other** pin of a switch: that side goes through a diode to a row, and rows are driven.

## What you need

* A multimeter with a continuity beeper.
* Two 1 kΩ resistors (anything from 330 Ω to 4.7 kΩ works) and a few jumper wires or tweezers.
* A 3.3 V point on the board. **Not 5 V:** USB VBUS is 5 V, and the RGB LED chain and the charger probably run from it. 5 V on a
  GPIO can damage the chip.

## Procedure

### 1. Find the pads (keyboard unplugged)

1. Pull the switches for **4** and **Backspace** (the GMK68 is hot-swap).
2. Find which socket contact is the column: it has continuity to the same contact under **R**, **F** and **C**
   (pull those switches too, or probe their socket pins from below). The other contact goes to a diode, not to the neighbouring keys.
   Do the same for **Backspace** with **\\** and **Enter**.
3. Find 3.3 V and GND. With the keyboard plugged in, measure against the USB connector shell (GND) and look for 3.3 V on the
   regulator's output or on a decoupling capacitor next to the MCU. Write down where it is, then unplug.

### 2. Make sure plugging in really resets the chip

The GMK68 has a battery. If the battery keeps the chip powered, plugging in USB is not a reset and the straps are never
sampled. Turn the mode switch to **off**, or wired mode with the battery disconnected, so the chip is only powered over USB.
If the ROM loader never appears, suspect this first.

### 3. Enter the ROM loader

1. Connect the GPIO0 column contact to 3.3 V through one resistor, and the GPIO15 column contact to 3.3 V through the other.
2. Plug in the USB cable while holding both.
3. Run `./gmk68flash.py list`. You should see a `rom-isp` device, FFFF:FA2F.
4. Release the straps once it is listed. The ROM loader samples them only at reset.

If nothing appears: check the two contacts and the 3.3 V point, check that the chip really lost power (step 2), and try
`lsusb` in case the ROM loader enumerates with a different ID.

### 4. Take a backup (read-only)

```sh
./gmk68flash.py dump                      # whole 512 KB flash -> gmk68_flash_0x02000000_<date>.bin
```

`dump` reads the whole flash twice and saves it only if both reads match. It prints a SHA-256 and a summary per region (platform,
app, settings, bootloader). It writes nothing to the keyboard. This is also the **only backup you will have** of the firmware now on
the keyboard, and of the platform and vendor bootloader, which no update file contains. Keep it somewhere safe.

Unplug, remove the straps, and plug in again: the keyboard should boot normally.

### 5. Test a recovery on purpose (writes flash)

Only this step proves the path, because it is the one you will need in a real failure. Enter the ROM loader again (step 3), then
reflash the firmware that is already on the keyboard:

```sh
./gmk68flash.py flash --dry-run ../P75_GMK68_3057_with_header.bin    # identifies the ROM loader, stops before erasing
./gmk68flash.py flash ../P75_GMK68_3057_with_header.bin              # erases and writes only 0x02027000-..., reads it all back
```

Through the ROM loader `flash` erases only the app area (never the platform, settings or bootloader), writes, reads every page back,
and launches the app. INGCHIPS notes that the ROM loader sometimes fails to start the program right after a USB download. If the
keyboard doesn't come back, unplug, remove the straps, and plug in again.

When the keyboard comes back as 36b0:3057, the recovery path works.

## SWD (optional, for debugging)

If SWD is on GPIO3/GPIO4 as on the dev board, the debug port is on the **Up/Down** column (SWCLK) and the **Left** column (SWDIO), plus GND.
Wire them the same way as the straps, from the column contacts, without resistors. Use a CMSIS-DAP probe or J-Link (INGCHIPS's pyOCD
target name is `ING91600`, [debugger setup](https://ingchips.github.io/docs/getting-started/setup_debuggers/)).

* The stock firmware turns those pins into matrix columns, which probably disconnects SWD once it starts. Attach while the chip sits in
  the ROM loader (step 3).
* The ChibiOS port's test images don't touch any pin except USB (GPIO16/17), so SWD may stay usable while they run. Until the port
  scans the matrix, a probe can inspect a hung or faulted test directly.
* None of this is verified: it depends on SWD's default pins on this chip, which INGCHIPS documents only for the dev board.
