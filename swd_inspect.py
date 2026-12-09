#!/usr/bin/env python3
"""Attach to a running GMK68 debug firmware over SWD and report where it is: core registers (with source lines), the
ing916_crash record and QMK's matrix. Reads only. Needs a build that leaves GPIO3/GPIO4 out of the matrix (the QMK
swddebug keymap) and its ELF for symbols."""
import argparse, logging, struct, subprocess, sys
logging.disable(logging.CRITICAL)
from pyocd.core.helpers import ConnectHelper

KINDS = {1: 'hard fault', 2: 'platform assertion', 3: 'ChibiOS halt', 4: 'rescue called', 5: 'bootloader requested'}

def symbols(elf):
    out = subprocess.run(['arm-none-eabi-nm', elf], capture_output=True, text=True, check=True).stdout
    return {f[2]: int(f[0], 16) for f in (l.split() for l in out.splitlines()) if len(f) == 3}

def where(elf, addr):
    if 0x02078000 <= addr < 0x02080000:
        return '  (vendor bootloader)'
    if 0x02002000 <= addr < 0x02027000:
        return '  (platform)'
    if addr < 0x00100000:
        return '  (mask ROM)'
    if not 0x02027000 <= addr < 0x02069000:
        return ''
    r = subprocess.run(['arm-none-eabi-addr2line', '-f', '-C', '-s', '-e', elf, hex(addr & ~1)], capture_output=True, text=True).stdout.split()
    return '  %s (%s)' % (r[0], r[1]) if len(r) >= 2 else ''

def cstr(t, addr, n=96):
    if addr == 0:
        return None
    try:
        b = bytes(t.read_memory_block8(addr, n))
    except Exception:
        return '<unreadable 0x%08X>' % addr
    return b.split(b'\0')[0].decode('ascii', 'replace')

def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('elf', help='ELF of the firmware on the keyboard')
    ap.add_argument('-f', '--frequency', type=int, default=1_000_000)
    ap.add_argument('--rows', type=int, default=5)
    args = ap.parse_args()
    sym = symbols(args.elf)
    s = ConnectHelper.session_with_chosen_probe(target_override='cortex_m', blocking=False,
        options={'connect_mode': 'attach', 'frequency': args.frequency, 'resume_on_disconnect': True})
    if s is None:
        sys.exit('no debug probe found')
    try:
        s.open()
    except Exception as e:
        sys.exit('could not connect over SWD: %s' % e)
    with s:
        t = s.board.target
        t.halt()
        regs = {r: t.read_core_register(r) for r in ('pc', 'lr', 'sp', 'msp', 'psp', 'xpsr', 'primask', 'control')}
        print('core (halted for reading, resumed afterwards):')
        for r in ('pc', 'lr'):
            print('  %-7s 0x%08X%s' % (r, regs[r], where(args.elf, regs[r])))
        print('  sp 0x%08X  msp 0x%08X  psp 0x%08X  xpsr 0x%08X (exception %d)  primask %d  control %d' % (
            regs['sp'], regs['msp'], regs['psp'], regs['xpsr'], regs['xpsr'] & 0x1FF, regs['primask'], regs['control']))
        iser = t.read_memory_block32(0xE000E100, 2)
        ispr = t.read_memory_block32(0xE000E200, 2)
        en = [i for i in range(64) if (iser[i // 32] >> (i % 32)) & 1]
        pend = [i for i in range(64) if (ispr[i // 32] >> (i % 32)) & 1]
        print('  VTOR 0x%08X  SysTick CTRL 0x%08X' % (t.read32(0xE000ED08), t.read32(0xE000E010)))
        print('  NVIC enabled IRQs: %s' % (' '.join(map(str, en)) or 'none'))
        print('  NVIC pending IRQs: %s' % (' '.join(map(str, pend)) or 'none'))
        if 'gmk68_boot_jump_step' in sym:
            print('gmk68_boot_jump_step = %d' % t.read32(sym['gmk68_boot_jump_step']))

        c = struct.unpack('<18I', bytes(t.read_memory_block8(sym['ing916_crash'], 72)))
        magic, kind, count, frame, (cfsr, hfsr, mmfar, bfar, icsr), text, line = c[0], c[1], c[2], c[3:11], c[11:16], c[16], c[17]
        if magic != 0x48535243:
            print('ing916_crash: empty (no failure recorded)')
        else:
            print('ing916_crash: %s (recorded %d time(s))' % (KINDS.get(kind, 'kind %d' % kind), count))
            if kind == 1:
                print('  faulting pc 0x%08X%s' % (frame[6], where(args.elf, frame[6])))
                print('  lr          0x%08X%s' % (frame[5], where(args.elf, frame[5])))
                print('  r0-r3 %s  r12 0x%08X  xpsr 0x%08X' % (' '.join('0x%08X' % x for x in frame[:4]), frame[4], frame[7]))
            print('  CFSR 0x%08X  HFSR 0x%08X  MMFAR 0x%08X  BFAR 0x%08X  ICSR 0x%08X' % (cfsr, hfsr, mmfar, bfar, icsr))
            txt = cstr(t, text)
            if txt is not None:
                print('  text: %s%s' % (txt, (' line %d' % line) if kind == 2 else ''))

        for name in ('raw_matrix', 'matrix'):
            if name in sym:
                rows = struct.unpack('<%dI' % args.rows, bytes(t.read_memory_block8(sym[name], 4 * args.rows)))
                print('%-10s ' % name + '  '.join('r%d:%05X' % (i, v) for i, v in enumerate(rows)))
        t.resume()

if __name__ == '__main__':
    main()
