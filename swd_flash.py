#!/usr/bin/env python3
"""Write the GMK68's ING916 flash over SWD by calling the chip's own mask-ROM flash routines.

  swd_flash.py check                       halt the core, call a read-only ROM routine (flash status register)
  swd_flash.py scratch-test [--addr A]     write a pattern to an erased, unused sector, verify, erase it again
  swd_flash.py restore BACKUP [--regions app,settings] [--rewrite]
                                           write sectors from a swd_dump.py backup where flash differs
  swd_flash.py write-app FILE              write an app image (raw, or an update file with its 128-byte header)
                                           at 0x02027000

The chip must be held in the ROM loader (GPIO0 strap, tap RS); see RECOVERY.md. The core is halted, data goes into RAM,
and ROM program_flash(dest, buf, size) (0x00003B9B, from the INGCHIPS SDK's BSP/eflash.c) runs with its return
address on a BKPT in RAM: it erases the 4 KB sectors it touches and programs them. Every sector is read back after
ROM DCacheFlush. The core is left halted: remove the straps and replug the keyboard afterwards.
"""
import argparse
import struct
import sys
import time

FLASH_BASE, FLASH_END, SECTOR = 0x02000000, 0x02080000, 0x1000
REGIONS = {  # same layout as gmk68flash.py / swd_dump.py
    'bootinfo': (0x02000000, 0x02002000),
    'platform': (0x02002000, 0x02027000),
    'app': (0x02027000, 0x02069000),
    'settings': (0x02069000, 0x02078000),
    'bootloader': (0x02078000, 0x02080000),
}
SYSTEM_REGIONS = ('bootinfo', 'platform', 'bootloader')
APP_BASE = REGIONS['app'][0]

ROM_PROGRAM_FLASH = 0x00003B9B      # int program_flash(uint32_t dest, const uint8_t *buf, uint32_t size)
ROM_DCACHE_FLUSH = 0x00000651       # void DCacheFlush(void)
ROM_FLASH_GET_STATUS = 0x0000084D   # uint16_t FlashGetStatusReg(void)

# RAM use, above the ROM's own stack (its initial SP is 0x20001068) and below the end of RAM.
STUB = 0x20004000                   # BKPT #0, BKPT #0
BUF = 0x20005000                    # one sector
STACK_TOP = 0x2000A000


class Rom:
    def __init__(self, target):
        from pyocd.core.target import Target
        self.t, self.Target = target, Target
        self.pc0, exc = self._halt()
        # In the ROM loader the core idles in mask-ROM code in thread mode. A previous swd_flash run leaves it on its
        # own return BKPT. Seen on the GMK68: the ROM loader sometimes ends up in a HardFault, or is halted inside an
        # interrupt handler. A system reset over SWD reruns the ROM boot with the straps still on and gets back to an
        # idle loader, so try that once before giving up.
        # A core running the app in thread mode (no straps) is left alone: a reset would only reboot the app.
        if not self._idle(self.pc0, exc) and (self.pc0 < 0x00100000 or exc != 0):
            print('core not idle in the ROM loader (PC 0x%08X, exception %d): resetting it over SWD' % (self.pc0, exc))
            try:
                self.t.reset(Target.ResetType.SYSRESETREQ)
            except Exception as e:
                print('reset failed: %s' % e)
            time.sleep(1.5)
            self.pc0, exc = self._halt()
            print('after the reset: PC 0x%08X, exception %d' % (self.pc0, exc))
        self.in_rom_loader = self._idle(self.pc0, exc)
        self.t.write_memory_block8(STUB, b'\x00\xbe\x00\xbe')

    def _halt(self):
        self.t.halt()
        if not self.t.is_halted():
            raise SystemExit('could not halt the core')
        return self.t.read_core_register('pc'), self.t.read_core_register('xpsr') & 0x1FF

    @staticmethod
    def _idle(pc, exc):
        return (pc < 0x00100000 and exc == 0) or pc in (STUB, STUB + 2)

    def call(self, func, *args, timeout=5.0):
        t = self.t
        for i, v in enumerate(args):
            t.write_core_register('r%d' % i, v)
        t.write_core_register('sp', STACK_TOP)
        t.write_core_register('lr', STUB | 1)
        t.write_core_register('xpsr', 0x01000000)        # Thumb
        t.write_core_register('primask', 1)              # no ROM interrupt handlers during the call
        t.write_core_register('pc', func & ~1)
        t.resume()
        end = time.time() + timeout
        while time.time() < end:
            if t.get_state() == self.Target.State.HALTED:
                break
            time.sleep(0.002)
        else:
            t.halt()
            raise SystemExit('ROM routine 0x%08X did not return within %.0f s (PC 0x%08X)' %
                             (func, timeout, t.read_core_register('pc')))
        pc = t.read_core_register('pc')
        if pc not in (STUB, STUB + 2):
            raise SystemExit('ROM routine 0x%08X stopped at PC 0x%08X, not at the return breakpoint' % (func, pc))
        return t.read_core_register('r0')

    def read(self, addr, n):
        return bytes(self.t.read_memory_block8(addr, n))

    def program_sector(self, addr, data):
        assert addr % SECTOR == 0 and len(data) == SECTOR and FLASH_BASE <= addr < FLASH_END
        self.t.write_memory_block8(BUF, data)
        if self.read(BUF, SECTOR) != data:
            raise SystemExit('RAM buffer readback failed at 0x%08X' % BUF)
        r = self.call(ROM_PROGRAM_FLASH, addr, BUF, SECTOR)
        self.call(ROM_DCACHE_FLUSH)
        back = self.read(addr, SECTOR)
        if back != data:
            bad = next(i for i in range(SECTOR) if back[i] != data[i])
            raise SystemExit('verify FAILED at 0x%08X (program_flash returned %d): flash 0x%02X, wanted 0x%02X' %
                             (addr + bad, r, back[bad], data[bad]))
        return r


def connect(freq):
    try:
        from pyocd.core.helpers import ConnectHelper
    except ImportError:
        raise SystemExit('needs pyOCD: pip install pyocd (a virtual environment is fine)')
    s = ConnectHelper.session_with_chosen_probe(
        target_override='cortex_m', blocking=False,
        options={'connect_mode': 'attach', 'frequency': freq, 'resume_on_disconnect': False})
    if s is None:
        raise SystemExit('no debug probe found')
    try:
        s.open()
    except Exception as e:                        # noqa: BLE001
        raise SystemExit('could not connect over SWD: %s' % e)
    return s


def confirm(args, what):
    print(what)
    if args.yes:
        return
    if input('type "write" to go ahead: ').strip() != 'write':
        raise SystemExit('cancelled, nothing written')


def progress(i, n, addr, state):
    print('\r  [%-40s] %d/%d  0x%08X %-9s' % ('#' * (40 * i // n), i, n, addr, state), end='', flush=True)


def write_sectors(rom, plan):
    """plan: list of (addr, data). Returns the number of sectors written."""
    for i, (addr, data) in enumerate(plan):
        progress(i, len(plan), addr, 'writing')
        rom.program_sector(addr, data)
    if plan:
        progress(len(plan), len(plan), plan[-1][0], 'verified')
        print()
    return len(plan)


def do_check(rom, args):
    print('core halted at PC 0x%08X (%s)' % (rom.pc0, 'mask ROM' if rom.pc0 < 0x00100000 else
                                             'return BKPT of an earlier run' if rom.in_rom_loader else 'not ROM!'))
    if not rom.in_rom_loader:
        raise SystemExit('the core is not in the ROM loader; enter it first (GPIO0 strap, tap RS)')
    sr = rom.call(ROM_FLASH_GET_STATUS)
    print('ROM FlashGetStatusReg() = 0x%04X (block protect bits 0x%02X)' % (sr & 0xFFFF, (sr >> 2) & 0x1F))
    rom.call(ROM_DCACHE_FLUSH)
    print('ROM DCacheFlush() returned; calling ROM routines over SWD works')
    return 0


def do_scratch(rom, args):
    addr = args.addr
    if not (REGIONS['app'][0] <= addr < REGIONS['app'][1]) or addr % SECTOR:
        raise SystemExit('--addr must be a sector inside the app area')
    if rom.read(addr, SECTOR) != b'\xff' * SECTOR:
        raise SystemExit('0x%08X is not erased; pick an unused sector' % addr)
    if not rom.in_rom_loader:
        raise SystemExit('the core is not in the ROM loader; enter it first')
    confirm(args, 'scratch test: write a pattern to the erased sector 0x%08X, verify, then erase it again' % addr)
    pattern = bytes((i * 7 + (i >> 8)) & 0xFF for i in range(SECTOR))
    t0 = time.time()
    r = rom.program_sector(addr, pattern)
    print('  pattern written and verified (program_flash returned %d, %.0f ms)' % (r, (time.time() - t0) * 1000))
    t0 = time.time()
    r = rom.program_sector(addr, b'\xff' * SECTOR)
    print('  sector erased again and verified (program_flash returned %d, %.0f ms)' % (r, (time.time() - t0) * 1000))
    print('scratch test passed: erase, program and verify over SWD work')
    return 0


def do_restore(rom, args):
    img = open(args.backup, 'rb').read()
    if len(img) != FLASH_END - FLASH_BASE:
        raise SystemExit('%s is %d bytes, not a 512 KB swd_dump.py backup' % (args.backup, len(img)))
    regions = [r.strip() for r in args.regions.split(',') if r.strip()]
    for r in regions:
        if r not in REGIONS:
            raise SystemExit('unknown region %r (known: %s)' % (r, ', '.join(REGIONS)))
        if r in SYSTEM_REGIONS and not args.allow_system:
            raise SystemExit('refusing to write %r without --allow-system' % r)
    if not rom.in_rom_loader:
        raise SystemExit('the core is not in the ROM loader; enter it first')
    plan, same = [], 0
    for r in regions:
        lo, hi = REGIONS[r]
        for a in range(lo, hi, SECTOR):
            want = img[a - FLASH_BASE:a - FLASH_BASE + SECTOR]
            if not args.rewrite and rom.read(a, SECTOR) == want:
                same += 1
                continue
            plan.append((a, want))
    print('%d sectors already match the backup, %d to write' % (same, len(plan)))
    if not plan:
        return 0
    confirm(args, 'restore %s from %s: %d sectors (%d KB)' % ('+'.join(regions), args.backup, len(plan), len(plan) * 4))
    n = write_sectors(rom, plan)
    print('restored %d sectors, all verified' % n)
    return 0


def do_write_app(rom, args):
    data = open(args.file, 'rb').read()
    if data[:8] == b'INGCHIPS':
        data = data[128:]
        print('update file: stripped the 128-byte header, %d bytes of app' % len(data))
    lo, hi = REGIONS['app']
    if len(data) > hi - lo:
        raise SystemExit('image is %d bytes; the app area holds %d' % (len(data), hi - lo))
    sp, rst = struct.unpack_from('<II', data, 0)
    if not (0x20000000 <= sp <= 0x20020000 and lo <= rst < hi and rst & 1):
        raise SystemExit('not an app image for 0x%08X (SP 0x%08X, reset 0x%08X)' % (lo, sp, rst))
    if not rom.in_rom_loader:
        raise SystemExit('the core is not in the ROM loader; enter it first')
    data += b'\xff' * (-len(data) % SECTOR)
    plan = [(lo + o, data[o:o + SECTOR]) for o in range(0, len(data), SECTOR)]
    confirm(args, 'write %s to 0x%08X: %d sectors (%d bytes)' % (args.file, lo, len(plan), len(data)))
    write_sectors(rom, plan)
    print('app written and verified. The rest of the app area was left as it was.')
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('-f', '--frequency', type=int, default=1_000_000, help='SWD clock in Hz (default 1 MHz)')
    ap.add_argument('--yes', action='store_true', help='do not ask for confirmation')
    sub = ap.add_subparsers(dest='cmd', required=True)
    sub.add_parser('check')
    sc = sub.add_parser('scratch-test')
    sc.add_argument('--addr', type=lambda x: int(x, 16), default=0x02060000, help='erased sector to use (hex)')
    rs = sub.add_parser('restore')
    rs.add_argument('backup')
    rs.add_argument('--regions', default='app', help='comma list of %s (default app)' % ', '.join(REGIONS))
    rs.add_argument('--rewrite', action='store_true', help='also rewrite sectors that already match')
    rs.add_argument('--allow-system', action='store_true', help='allow bootinfo, platform and bootloader')
    wa = sub.add_parser('write-app')
    wa.add_argument('file')
    args = ap.parse_args()

    session = connect(args.frequency)
    try:
        rom = Rom(session.board.target)
        return {'check': do_check, 'scratch-test': do_scratch, 'restore': do_restore,
                'write-app': do_write_app}[args.cmd](rom, args)
    finally:
        session.close()
        print('core left halted: remove the straps and replug the keyboard to boot it')


if __name__ == '__main__':
    sys.exit(main())
