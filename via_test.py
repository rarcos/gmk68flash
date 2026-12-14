#!/usr/bin/env python3
"""Talk to the GMK68's QMK firmware over the VIA raw HID interface (usage page 0xFF60).

  via_test.py info                 protocol version, layer count, firmware version
  via_test.py dump                 the whole dynamic keymap, decoded, compared with the via keymap's keymap.c
  via_test.py get L R C            one keycode
  via_test.py set L R C KEYCODE    write one keycode (hex like 0x0004 or a name like KC_A), then read it back
  via_test.py matrix SECONDS       print the live switch matrix whenever it changes (needs a VIA_INSECURE build;
                                   otherwise QMK answers all zeros)
  via_test.py keyscan [SECONDS]    the GMK68 key scanner's counters (cycles, entries, overflows, timeouts, most keys
                                   in one cycle); with SECONDS, the rates over that time
  via_test.py ble                  the Bluetooth driver's counters (builds with GMK68_BLUETOOTH=yes)
  via_test.py power                battery, power saving and BLE host thread counters (wireless builds)
  via_test.py trace                the trace of the chip's last sleep (kept across a reset)
  via_test.py bootloader           jump to the vendor bootloader (36b0:33ff), for when the keys can't be used

Keycode names come from a QMK tree: $QMK_HOME, else ../qmk_firmware next to this script. The expected keymap (dump)
comes from the VIA userspace that holds the via keymap: $QMK_USERSPACE.
Needs read/write access to the keyboard's /dev/hidraw* (the desktop session usually has it).
"""
import glob, os, re, select, sys, time

QMK = os.environ.get('QMK_HOME') or os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'qmk_firmware')
ROWS, COLS = 5, 17

def keycode_names():
    names = {}
    if not os.path.exists(QMK + '/quantum/keycodes.h'):
        sys.exit('QMK tree not found at %s: set QMK_HOME' % QMK)
    for line in open(QMK + '/quantum/keycodes.h'):
        m = re.match(r'\s+([A-Z][A-Z0-9_]*)\s*=\s*(0x[0-9A-Fa-f]+|[A-Z][A-Z0-9_]*)\s*,', line)
        if m:
            v = m.group(2)
            names[m.group(1)] = int(v, 16) if v.startswith('0x') else names.get(v)
    return names

NAMES = keycode_names()
BYVAL = {}
for n, v in NAMES.items():
    if v is not None and (v not in BYVAL or (n.startswith('KC_') and len(n) < len(BYVAL[v]))):
        BYVAL[v] = n

def name(v):
    if 0x5220 <= v <= 0x523F:
        return 'MO(%d)' % (v - 0x5220)
    return BYVAL.get(v, '0x%04X' % v)

def open_via():
    for h in sorted(glob.glob('/sys/class/hidraw/hidraw*')):
        ue = open(h + '/device/uevent').read().upper()
        if '36B0' in ue and '3057' in ue:
            rd = open(h + '/device/report_descriptor', 'rb').read()
            if b'\x06\x60\xff' in rd:
                return os.open('/dev/' + os.path.basename(h), os.O_RDWR)
    sys.exit('no VIA interface found on 36b0:3057 (is the VIA build flashed?)')

FD = None

def cmd(*b):
    global FD
    if FD is None:
        FD = open_via()
    msg = bytes(b) + bytes(32 - len(b))
    os.write(FD, b'\x00' + msg)
    end = time.time() + 1.0
    while time.time() < end:
        if select.select([FD], [], [], 0.1)[0]:
            r = os.read(FD, 64)
            if r[0] == msg[0]:
                return r
    sys.exit('no answer to command 0x%02X' % b[0])

def expected_keymap():
    if not os.environ.get('QMK_USERSPACE'):
        sys.exit('dump compares with the via keymap: set QMK_USERSPACE to the VIA userspace checkout')
    src = open(os.environ['QMK_USERSPACE'] + '/keyboards/zuoya/gmk68/keymaps/via/keymap.c').read()
    import json
    info = json.load(open(QMK + '/keyboards/zuoya/gmk68/keyboard.json'))
    layout = info['layouts']['LAYOUT_65_ansi']['layout']
    layers = []
    for body in re.findall(r'LAYOUT_65_ansi\((.*?)\n\s*\)', src, re.S):
        toks = [t.strip() for t in re.sub(r'//[^\n]*', '', body).replace('\n', ' ').split(',') if t.strip()]
        km = {}
        for key, tok in zip(layout, toks):
            km[tuple(key['matrix'])] = tok
        layers.append(km)
    return layers

ALIASES = {'_______': 'KC_TRANSPARENT', 'XXXXXXX': 'KC_NO'}

def tok_value(tok):
    tok = ALIASES.get(tok, tok)
    m = re.match(r'MO\((\d+)\)', tok)
    if m:
        return 0x5220 + int(m.group(1))
    if tok in NAMES:
        return NAMES[tok]
    for pre in ('KC_',):
        if pre + tok in NAMES:
            return NAMES[pre + tok]
    return None

def main():
    a = sys.argv[1:]
    if not a or a[0] == 'info':
        r = cmd(0x01); print('VIA protocol version %d' % (r[1] << 8 | r[2]))
        r = cmd(0x11); print('layers %d' % r[1])
        r = cmd(0x02, 0x04); print('firmware version 0x%08X' % int.from_bytes(r[2:6], 'big'))
        r = cmd(0x02, 0x01); print('uptime %d ms' % int.from_bytes(r[2:6], 'big'))
    elif a[0] == 'dump':
        layers = cmd(0x11)[1]
        total = layers * ROWS * COLS * 2
        buf = b''
        while len(buf) < total:
            n = min(28, total - len(buf))
            r = cmd(0x12, len(buf) >> 8, len(buf) & 0xFF, n)
            buf += r[4:4 + n]
        exp = expected_keymap()
        bad = 0
        for L in range(layers):
            used = [(r, c) for r in range(ROWS) for c in range(COLS)]
            for (r, c) in used:
                v = int.from_bytes(buf[(L * ROWS * COLS + r * COLS + c) * 2:][:2], 'big')
                want = exp[L].get((r, c)) if L < len(exp) else None
                wv = tok_value(want) if want else None
                if want is not None and wv != v:
                    bad += 1
                    print('  layer %d [%d,%d]: keyboard %s, keymap.c %s' % (L, r, c, name(v), want))
            print('layer %d: %s' % (L, ' '.join(name(int.from_bytes(buf[(L * ROWS * COLS + i) * 2:][:2], 'big'))
                                               for i in range(8)) + ' ...'))
        print('%d of the keymap.c positions differ' % bad)
    elif a[0] == 'get':
        L, R, C = map(int, a[1:4])
        r = cmd(0x04, L, R, C); print('layer %d [%d,%d] = %s' % (L, R, C, name(r[4] << 8 | r[5])))
    elif a[0] == 'set':
        L, R, C = map(int, a[1:4])
        v = int(a[4], 16) if a[4].startswith('0x') else NAMES[a[4]]
        cmd(0x05, L, R, C, v >> 8, v & 0xFF)
        r = cmd(0x04, L, R, C); print('layer %d [%d,%d] set to %s, reads back %s' % (L, R, C, name(v), name(r[4] << 8 | r[5])))
    elif a[0] == 'matrix':
        end, prev = time.time() + float(a[1]), None
        while time.time() < end:
            r = cmd(0x02, 0x03, 0x00)                  # value id, row offset
            rows = []
            for i in range(ROWS):
                b = r[3 + i * 3: 6 + i * 3]                 # after cmd, id, offset: 3 bytes per row (17 columns), big-endian
                rows.append(int.from_bytes(b, 'big'))
            pressed = [(i, c) for i in range(ROWS) for c in range(COLS) if rows[i] >> c & 1]
            if pressed != prev:
                print('%s pressed: %s' % (time.strftime('%T'), ' '.join('[%d,%d]' % p for p in pressed) or '-'), flush=True)
                prev = pressed
            time.sleep(0.05)
    elif a[0] == 'keyscan':
        keyscan(a[1:])
    elif a[0] == 'ble':
        ble()
    elif a[0] == 'power':
        power()
    elif a[0] == 'trace':
        trace()
    elif a[0] == 'bootloader':
        bootloader()

# gmk68_ble.h, GMK68_BLE_ST_*
BLE_NAMES = ('connects', 'disconnects', 'last disconnect reason', 'resolve ok', 'resolve fail', 'last resolve index',
             'paired', 'reestablished', 'sm fails', 'last sm fail', 'rejects', 'last reject', 'last host key',
             'kv puts', 'last put (key<<8|len)', 'sm_config fails', 'slot keys', 'kv keys 0-3', 'kv keys 4-7',
             'adv starts', 'att reads other', 'last att read other', 'state')
BLE_REJECTS = ('none', 'slot changed/off', 'just works outside pairing', 'paired outside pairing',
               'known host while pairing', 'not the slot\'s host', 'sm failed', 'no encryption in time')
BLE_STATES = ('off', 'starting', 'no bond', 'reconnecting', 'pairing', 'connected', 'error', 'waiting for a key')

def ble():
    for i, n in enumerate(BLE_NAMES):
        r = cmd(0x08, 0x00, 0x07, i)                   # custom channel 0, value id 7, counter index
        if r[0] == 0xFF:
            sys.exit('the firmware has no Bluetooth counters')
        v = int.from_bytes(r[4:8], 'big')
        if n == 'last reject' and v < len(BLE_REJECTS):
            extra = ' (%s)' % BLE_REJECTS[v]
        elif n == 'state' and v < len(BLE_STATES):
            extra = ' (%s)' % BLE_STATES[v]
        elif n in ('slot keys', 'kv keys 0-3', 'kv keys 4-7', 'last put (key<<8|len)'):
            extra = ' (%s)' % ' '.join('%d' % (v >> (8 * k) & 0xFF) for k in range(4))
        elif n == 'last host key' and v >= 0x80000000:
            extra = ' (%d)' % (v - (1 << 32))
        else:
            extra = ''
        print('%-24s 0x%08x %d%s' % (n, v, v, extra))

# gmk68_power.h, GMK68_PWR_ST_*
POWER_NAMES = ('battery mV', 'level %', 'charge', 'USB power pin (GPIO30)', 'charge pin (GPIO23)', 'measurements',
               'ADC raw', 'ADC flags', 'power state', 'lights off count', 'sleep count', 'host runs', 'host waits',
               'host wake timeouts', 'host queue sends', 'host queue sends ISR', 'host event sets',
               'host event sets ISR', 'host events created', 'host queues created', 'main loops', 'uptime ms',
               'BLE controller heap free', '2.4G enters', '2.4G leaves', '2.4G alloc fails', '2.4G heap at enter',
               '2.4G heap at leave', 'chip sleeps', 'chip sleep ms', 'chip wakes by key', 'chip wakes by USB',
               'chip wakes by radio', 'PS sleeps', 'PS deep sleeps', 'PS refused', 'PS ms asleep',
               'PS last wake GPIO', 'PS last wake other', 'PS irqs lost', 'PS max ticks')
POWER_CHARGE = ('on battery', 'charging', 'full')
POWER_STATES = ('active', 'lights off', 'sleep')

# gmk68_power.c: the chip sleep's trace (stat indices 0x7F, 0x80-0xFF)
TRACE_POINTS = {1: 'suppress (ticks asked)', 2: 'planned (ticks)', 3: 'pre_sleep (ticks)', 4: 'query', 5: 'allowed',
                6: 'post_sleep', 7: 'wakeup (reason << 8 | mode)', 8: 'restored', 9: 'awake',
                10: 'resumed (ticks slept)', 20: 'enter (ms)', 21: 'USB stopped (state before)',
                22: 'wake sources set (ms)', 23: 'power saving on (ms)', 24: 'wait (ms)',
                25: 'woken (1 key, 2 USB, 3 radio)', 26: 'power saving off (ms)', 27: 'matrix back (ms)',
                28: 'USB back (ms)', 29: 'GPIO ISR (GPIO1 << 12 | GPIO0)', 30: 'wakeup cb (1 slept, 2 pending)'}
TRACE_LEN = 128

def trace():
    def stat(i):
        r = cmd(0x08, 0x00, 0x08, i)
        if r[0] == 0xFF:
            sys.exit('the firmware has no power counters (not a wireless build?)')
        return int.from_bytes(r[4:8], 'big')
    head = stat(0x7F)
    if head == 0xFFFFFFFF:
        sys.exit('no trace in RAM')
    count, boots = head & 0xFFFFFF, head >> 24
    n = min(count, TRACE_LEN)
    print('trace: %d points, the last %d; %d boots since it began' % (count, n, boots))
    for k in range(count - n, count):
        v = stat(0x80 + k % TRACE_LEN)
        p, val = v >> 24, v & 0xFFFFFF
        print('%5d %-32s %d (0x%x)' % (k, TRACE_POINTS.get(p, 'point %d' % p), val, val))

def power():
    for i, n in enumerate(POWER_NAMES):
        r = cmd(0x08, 0x00, 0x08, i)                   # custom channel 0, value id 8, counter index
        if r[0] == 0xFF:
            sys.exit('the firmware has no power counters (not a wireless build?)')
        v = int.from_bytes(r[4:8], 'big')
        if n == 'charge' and v < len(POWER_CHARGE):
            extra = ' (%s)' % POWER_CHARGE[v]
        elif n == 'power state' and v < len(POWER_STATES):
            extra = ' (%s)' % POWER_STATES[v]
        elif n == 'ADC flags':
            extra = ' (%s)' % ', '.join(f for b, f in ((1, 'factory calibration'), (2, 'calibrated voltage'),
                                                          (4, 'last measurement timed out')) if v & b) if v else ''
        elif n == 'level %' and v == 255:
            extra = ' (not measured yet)'
        else:
            extra = ''
        print('%-24s 0x%08x %d%s' % (n, v, v, extra))

KEYSCAN_NAMES = ('cycles', 'entries', 'overflows', 'timeouts', 'max keys/cycle')

def keyscan_counters():
    out = []
    for vid in range(2, 7):                            # custom channel 0, value ids 2-6
        r = cmd(0x08, 0x00, vid)
        if r[0] == 0xFF:
            sys.exit('the firmware has no key scanner counters (GPIO-scanned build?)')
        out.append(int.from_bytes(r[3:7], 'big'))
    return out

def keyscan(a):
    t0, c0 = time.time(), keyscan_counters()
    print('  '.join('%s %d' % kv for kv in zip(KEYSCAN_NAMES, c0)))
    if a:
        time.sleep(float(a[0]))
        t1, c1 = time.time(), keyscan_counters()
        dt = t1 - t0
        print('over %.1f s: %.1f cycles/s (%.3f ms each), %.1f entries/s, %d overflows, %d timeouts, max keys/cycle %d'
              % (dt, (c1[0] - c0[0]) / dt, dt * 1000 / max(1, c1[0] - c0[0]), (c1[1] - c0[1]) / dt,
                 c1[2] - c0[2], c1[3] - c0[3], c1[4]))

def bootloader():
    cmd(0x0B, *b'GMK68BOOT')                           # id_bootloader_jump + the GMK68's guard
    print('jumping: the keyboard leaves USB and comes back as 36b0:33ff in about a second')

if __name__ == '__main__':
    main()
