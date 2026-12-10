#!/usr/bin/env python3
"""Read the ING916 port's USB debug trace over SWD and decode it. Needs a build with ING916_USB_TRACE=TRUE that leaves
GPIO3/GPIO4 free for SWD (the USB test demo, or QMK's swddebug keymap), and its ELF for the symbols. Reads only; the
target keeps running. Each line: system time (ms, low 16 bits), time since the first event from the cycle counter, event."""
import argparse, logging, struct, subprocess, sys
logging.disable(logging.CRITICAL)
from pyocd.core.helpers import ConnectHelper

TRACE_SIZE = 128
WORDS = {'R': 'bus reset, PCGCCTL %08X DSTS %08X', 'E': 'enumeration done, GINTSTS %08X DSTS %08X',
         'U': 'suspend, GINTSTS %08X DSTS %08X', 'W': 'wake-up, PCGCCTL %08X DSTS %08X',
         'F': 'resume seen by SOF, PCGCCTL %08X DSTS %08X', 'I': 'IN start, ep %d, %d bytes',
         'O': 'EP0 OUT done (data requested), DOEPTSIZ %08X DOEPCTL %08X',
         'o': 'EP0 OUT done (no data requested), DOEPTSIZ %08X DOEPCTL %08X'}

def symbols(elf):
    out = subprocess.run(['arm-none-eabi-nm', elf], capture_output=True, text=True, check=True).stdout
    return {f[2]: int(f[0], 16) for f in (l.split() for l in out.splitlines()) if len(f) == 3}

def function(elf, addr):
    r = subprocess.run(['arm-none-eabi-addr2line', '-f', '-s', '-e', elf, hex(addr & ~1)], capture_output=True, text=True).stdout.split()
    return r[0] if r else hex(addr)

def describe(elf, ev, d, hclk):
    if ev == 'S':
        bm, br, wv, wi, wl = struct.unpack('<BBHHH', d)
        return 'SETUP bmRequestType %02X bRequest %02X wValue %04X wIndex %04X wLength %d' % (bm, br, wv, wi, wl)
    a, b = struct.unpack('<II', d)
    if ev in 'Tt':
        return '%s stall, ep %d, from %s' % ('IN' if ev == 'T' else 'OUT', a, function(elf, b))
    return WORDS[ev] % (a, b) if ev in WORDS else 'unknown event %r' % ev

def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('elf', help='ELF of the running build, for the trace symbols')
    ap.add_argument('-f', '--frequency', type=int, default=100_000, help='SWD clock in Hz (default 100 kHz)')
    ap.add_argument('--hclk', type=int, default=112_000_000, help='core clock in Hz, to convert cycles (default 112 MHz)')
    args = ap.parse_args()
    sym = symbols(args.elf)
    if 'ing916_usb_trace' not in sym:
        sys.exit('%s has no USB trace: build it with ING916_USB_TRACE=TRUE' % args.elf)
    s = ConnectHelper.session_with_chosen_probe(target_override='cortex_m', blocking=False,
        options={'connect_mode': 'attach', 'frequency': args.frequency, 'resume_on_disconnect': True})
    if s is None:
        sys.exit('no debug probe found')
    with s:
        t = s.board.target
        n = min(t.read32(sym['ing916_usb_trace_count']), TRACE_SIZE)
        # Single word reads: block reads have failed over the GMK68's SWD wiring.
        raw = b''.join(struct.pack('<I', t.read32(sym['ing916_usb_trace'] + 4 * i)) for i in range(4 * n))
    print('%d events%s' % (n, ' (trace full)' if n == TRACE_SIZE else ''))
    c0 = None
    for i in range(n):
        cycles, ms, ev, _ = struct.unpack_from('<IHBB', raw, 16 * i)
        c0 = cycles if c0 is None else c0
        print('%5d ms %10.3f ms  %s' % (ms, ((cycles - c0) & 0xFFFFFFFF) * 1000.0 / args.hclk,
                                        describe(args.elf, chr(ev), raw[16 * i + 8:16 * i + 16], args.hclk)))

if __name__ == '__main__':
    main()
