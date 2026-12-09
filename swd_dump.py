#!/usr/bin/env python3
"""Read-only SWD access to the GMK68's ING916 through a CMSIS-DAP probe (e.g. a Pico running debugprobe).

  swd_dump.py check          identify the chip and read the first bytes of ROM, platform and app
  swd_dump.py dump [-o FILE] read the whole 512 KB flash twice; save it only if both reads match

It attaches without halting or resetting the core and only reads memory over the AHB access port: nothing
is written to the chip. SWCLK = GPIO3 (Up/Down column), SWDIO = GPIO4 (Left column). The stock firmware
turns those pins into matrix columns, so enter the ROM loader first (GPIO0 strap on, tap RS).
"""
import argparse
import hashlib
import os
import struct
import sys
import time

FLASH_BASE, FLASH_END = 0x02000000, 0x02080000
REGIONS = [  # same layout as gmk68flash.py
    (0x02000000, 0x02002000, 'boot info'),
    (0x02002000, 0x02027000, 'INGCHIPS platform'),
    (0x02027000, 0x02069000, 'app'),
    (0x02069000, 0x02078000, 'settings'),
    (0x02078000, 0x02080000, 'vendor bootloader'),
]
CHUNK = 0x1000


def connect(freq, halt=False):
    try:
        from pyocd.core.helpers import ConnectHelper
    except ImportError:
        raise SystemExit('needs pyOCD: pip install pyocd (a virtual environment is fine)')
    return ConnectHelper.session_with_chosen_probe(
        target_override='cortex_m', blocking=False,
        options={'connect_mode': 'attach', 'frequency': freq, 'resume_on_disconnect': not halt})


def hexs(b):
    return ' '.join('%08X' % w for w in struct.unpack('<%dI' % (len(b) // 4), b))


def do_check(target, dp):
    print('DP IDR   0x%08X' % dp)
    cpuid = target.read32(0xE000ED00)
    part = (cpuid >> 4) & 0xFFF
    print('CPUID    0x%08X (%s)' % (cpuid, {0xC24: 'Cortex-M4', 0xC23: 'Cortex-M3', 0xC60: 'Cortex-M0+'}.get(part, 'part 0x%03X' % part)))
    for addr, what in ((0x00000000, 'ROM'), (0x02000000, 'flash: boot info'),
                       (0x02002000, 'flash: platform'), (0x02027000, 'flash: app')):
        try:
            b = bytes(target.read_memory_block8(addr, 16))
            print('0x%08X %-17s %s' % (addr, what, hexs(b)))
        except Exception as e:                    # noqa: BLE001
            print('0x%08X %-17s read failed: %s' % (addr, what, e))
    sp, rst = struct.unpack('<II', bytes(target.read_memory_block8(0x02027000, 8)))
    ok = 0x20000000 <= sp <= 0x20020000 and FLASH_BASE <= rst < FLASH_END and rst & 1
    print('app vector table looks %s (SP 0x%08X, reset 0x%08X)' % ('valid' if ok else 'WRONG', sp, rst))
    return 0 if ok else 1


def read_all(target, n):
    buf = bytearray()
    for a in range(FLASH_BASE, FLASH_END, CHUNK):
        buf += bytes(target.read_memory_block8(a, CHUNK))
        done = a + CHUNK - FLASH_BASE
        bar = '#' * (40 * done // (FLASH_END - FLASH_BASE))
        print('\r  read %d [%-40s] %3d KB' % (n, bar, done // 1024), end='', flush=True)
    print()
    return bytes(buf)


def do_dump(target, out):
    if os.path.exists(out):
        raise SystemExit('%s exists; not overwriting it' % out)
    t0 = time.time()
    a, b = read_all(target, 1), read_all(target, 2)
    if a != b:
        bad = [FLASH_BASE + i for i in range(0, len(a), 256) if a[i:i + 256] != b[i:i + 256]]
        raise SystemExit('the two reads differ in %d pages (first 0x%08X); nothing was saved' % (len(bad), bad[0]))
    with open(out, 'wb') as f:
        f.write(a)
    print('saved %d bytes to %s in %.0f s' % (len(a), out, time.time() - t0))
    print('sha256 %s' % hashlib.sha256(a).hexdigest())
    for lo, hi, name in REGIONS:
        r = a[lo - FLASH_BASE:hi - FLASH_BASE]
        print('  0x%08X-0x%08X %-18s %3d KB, %3d%% 0xFF' % (lo, hi - 1, name, len(r) // 1024, r.count(0xFF) * 100 // len(r)))
    i = a.find(bytes.fromhex('12010002000000') + b'\x40\xb0\x36')
    if i >= 0:
        print('  USB device descriptor 36b0:%04x at 0x%08X' % (struct.unpack_from('<H', a, i + 10)[0], FLASH_BASE + i))
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('cmd', choices=('check', 'dump'))
    ap.add_argument('-o', '--output', help='dump file (default gmk68_swd_flash_<date>.bin)')
    ap.add_argument('-f', '--frequency', type=int, default=1_000_000, help='SWD clock in Hz (default 1 MHz)')
    ap.add_argument('--halt', action='store_true', help='halt the core and leave it halted (keeps the ROM loader from '
                    'doing anything while reading; replug the keyboard afterwards)')
    args = ap.parse_args()
    session = connect(args.frequency, args.halt)
    if session is None:
        raise SystemExit('no debug probe found')
    try:
        session.open()
    except Exception as e:                        # noqa: BLE001
        raise SystemExit('could not connect over SWD: %s\n(check GND, SWCLK -> Up/Down column, SWDIO -> Left column, '
                         'and that the keyboard is in the ROM loader)' % e)
    try:
        target = session.board.target
        if args.halt:
            target.halt()
            print('core halted at PC 0x%08X' % target.read_core_register('pc'))
        dp = target.dp.dpidr.idr if hasattr(target.dp, 'dpidr') else 0
        if args.cmd == 'check':
            return do_check(target, dp)
        out = args.output or time.strftime('gmk68_swd_flash_%Y%m%d-%H%M%S.bin')
        return do_dump(target, out)
    finally:
        session.close()


if __name__ == '__main__':
    sys.exit(main())
