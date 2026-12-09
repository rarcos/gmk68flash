#!/usr/bin/env python3
"""gmk68flash: USB flashing utility for the GMK68 / P75-port firmware (INGCHIPS ING916x), Linux.

Stage 1, the running firmware (decoded from the firmware, see README):
    HID interface with report ID 0x3F (vendor page 0xFF00), 63-byte reports carrying
    [Transport] frames, which carry [CMD] packets: 0xC0 = jump to USB bootloader. (0xA3 = reboot
    exists but is deliberately not offered: on this keyboard it hangs the firmware until a replug.)
Stage 2, the bootloader:
    The keyboard's bootloader (36b0:33FF) is a HID device with report ID 0x3F running the same
    [Transport] layer. Its IAP commands were decoded from the vendor updater: 0xA0 header (the 128-byte
    update header), 0xA1 block (block#, offset, 256 bytes), 0xA4 finish (delay_ms). Devices that speak
    the INGCHIPS USB download protocol (tools/icsdw916.py: bulk EP 0x01/0x82, "#$stera", "#$u2fsh", ...),
    such as the ING916 ROM loader (FFFF:FA2F), are flashed with that protocol instead.

Commands:
    list                    show matching USB devices and their mode
    probe [-o FILE]         dump descriptors of matching devices (JSON)
    bootloader              ask the running firmware to jump to its USB bootloader, then probe it
    blprobe                 check (read-only) that the bootloader answers the [Transport] layer
    decode CAPTURE          print [Transport]/[CMD] traffic from a usbmon pcap/pcapng of a vendor update
    dump [-o FILE] [--start A] [--end A]
                            read-only backup of the whole flash through the ING916 ROM loader (FFFF:FA2F),
                            read twice and saved only if both reads match (see RECOVERY.md)
    flash FILE [--yes] [--dry-run] [--no-launch]
                            flash a firmware image (vendor update file with INGCHIPS header, or raw
                            app image for 0x02027000)
    selftest                check the protocol encoders against a model of the firmware's parser
"""
import argparse
import glob
import hashlib
import json
import os
import select
import struct
import sys
import termios
import time

APP_VID = 0x36B0
APP_PIDS = {0x3057: 'GMK68 (36b0:3057)', 0x3013: 'GMK68/M68 stock V102 (36b0:3013)', 0x302B: 'P75 (36b0:302b)'}
VENDOR_BL_PID = 0x33FF                 # the keyboard's own USB bootloader (VID not known; matched on PID)
ROM_ISP = (0xFFFF, 0xFA2F)             # ING916 ROM USB download mode (entered by boot strap, not by software)

FLASH_BASE, FLASH_END = 0x02000000, 0x02080000   # 512 KB on-chip flash
PLATFORM_BASE = 0x02002000
APP_BASE = 0x02027000
APP_LIMIT = 0x02069000                 # first settings sector: never written by this tool
BOOTLOADER_BASE = 0x02078000
HDR_LEN = 128

CMD_JUMP_BOOT = 0xC0                   # "SB": payload u16 delay_ms (<= 1000)
CMD_REBOOT = 0xA3                      # "RB": payload u16 delay_ms (<= 1000)
REPORT_ID = 0x3F
REPORT_LEN = 64                        # report ID + 63 bytes


# ---------------------------------------------------------------------------------------------
# checksums
# ---------------------------------------------------------------------------------------------
def crc16_modbus(data: bytes) -> int:
    c = 0xFFFF
    for x in data:
        c ^= x
        for _ in range(8):
            c = (c >> 1) ^ 0xA001 if c & 1 else c >> 1
    return c


def crc16_fw(data: bytes) -> int:
    """The firmware's / INGCHIPS calc_crc_16 value: CRC16-Modbus with its bytes swapped.
    Senders store it little-endian, so the bytes on the wire are the Modbus CRC big-endian."""
    c = crc16_modbus(data)
    return ((c & 0xFF) << 8) | (c >> 8)


def bcc(data: bytes) -> int:
    v = 0
    for x in data:
        v ^= x
    return v


# ---------------------------------------------------------------------------------------------
# stage 1: [CMD] packets inside [Transport] frames inside HID reports
# ---------------------------------------------------------------------------------------------
def cmd_packet(cmd: int, payload: bytes) -> bytes:
    body = bytes([cmd]) + struct.pack('<H', len(payload)) + payload
    return body + struct.pack('<H', crc16_fw(body))


def transport_frame(payload: bytes) -> bytes:
    # [0]=0xAA, [1]=flags (bit7 direction 0 = host->device, bit6 pack type 0),
    # [2..3]=pack number (bit15 = first pack, low 15 bits = packs still to follow), [4..5]=length,
    # payload, BCC = XOR over bytes 1 .. 5+len.
    assert len(payload) <= REPORT_LEN - 1 - 7
    f = bytes([0xAA, 0x00]) + struct.pack('<HH', 0x8000, len(payload)) + payload
    return f + bytes([bcc(f[1:])])


def hid_report(frame: bytes) -> bytes:
    return (bytes([REPORT_ID]) + frame).ljust(REPORT_LEN, b'\0')


TRANSPORT_ERRORS = {1: 'bad header', 2: 'bad direction', 3: 'bad pack type / length', 4: 'pack sequence',
                    5: 'too short', 6: 'BCC mismatch', 7: 'buffer overflow'}
CMD_STATUS = {0x00: 'OK', 0xE0: 'unsupported command', 0xE1: 'payload length', 0xE2: 'CRC error',
              0xE7: 'bad parameter'}


def parse_reply(report: bytes):
    """Decode a device->host report. Returns (kind, info)."""
    d = report[1:] if report[:1] == bytes([REPORT_ID]) else report
    if len(d) < 7 or d[0] != 0xAA:
        return 'unknown', d[:16].hex()
    flags, pnum, ln = d[1], struct.unpack_from('<H', d, 2)[0], struct.unpack_from('<H', d, 4)[0]
    if ln == 0 and not any(d[1:7]):
        return 'ack', None
    if 6 + ln >= len(d):
        return 'unknown', d[:16].hex()
    if bcc(d[1:6 + ln]) != d[6 + ln]:
        return 'bad-bcc', d[:16].hex()
    p = d[6:6 + ln]
    if flags & 0x40:
        return 'transport-error', TRANSPORT_ERRORS.get(p[0] if p else -1, 'code %r' % (p[:1],))
    if p[:1] == b'\xb0' and len(p) >= 3:
        return 'cmd-status', (p[2], p[1], CMD_STATUS.get(p[1], 'status 0x%02X' % p[1]))
    return 'frame', p.hex()


# ---------------------------------------------------------------------------------------------
# Linux USB / hidraw discovery (sysfs, no extra packages)
# ---------------------------------------------------------------------------------------------
def _read(path, default=''):
    try:
        with open(path, 'rb') as f:
            return f.read().decode(errors='replace').strip()
    except OSError:
        return default


def usb_devices():
    out = []
    for d in sorted(glob.glob('/sys/bus/usb/devices/*')):
        vid, pid = _read(d + '/idVendor'), _read(d + '/idProduct')
        if not vid:
            continue
        v, p = int(vid, 16), int(pid, 16)
        mode = None
        if v == APP_VID and p in APP_PIDS:
            mode = 'firmware'
        elif p == VENDOR_BL_PID:
            mode = 'vendor-bootloader'
        elif (v, p) == ROM_ISP:
            mode = 'rom-isp'
        if mode:
            out.append(dict(path=d, sysname=os.path.basename(d), vid=v, pid=p, mode=mode,
                            manufacturer=_read(d + '/manufacturer'), product=_read(d + '/product'),
                            busnum=int(_read(d + '/busnum', '0')), devnum=int(_read(d + '/devnum', '0'))))
    return out


def interfaces(dev_path):
    res = []
    for i in sorted(glob.glob(dev_path + '/' + os.path.basename(dev_path) + ':*')):
        eps = []
        for e in sorted(glob.glob(i + '/ep_*')):
            eps.append(dict(address=_read(e + '/bEndpointAddress'), type=_read(e + '/type'),
                            max_packet=_read(e + '/wMaxPacketSize'), interval=_read(e + '/interval')))
        hid = []
        for h in glob.glob(i + '/*/hidraw/hidraw*'):
            rd = b''
            try:
                rd = open(os.path.join(os.path.dirname(os.path.dirname(h)), 'report_descriptor'), 'rb').read()
            except OSError:
                pass
            hid.append(dict(node='/dev/' + os.path.basename(h), report_descriptor=rd.hex()))
        res.append(dict(name=os.path.basename(i), cls=_read(i + '/bInterfaceClass'),
                        subcls=_read(i + '/bInterfaceSubClass'), proto=_read(i + '/bInterfaceProtocol'),
                        driver=os.path.basename(os.path.realpath(i + '/driver')) if os.path.exists(i + '/driver') else None,
                        endpoints=eps, hidraw=hid))
    return res


def find_cmd_hidraw(dev):
    """The hidraw node of the interface whose report descriptor declares report ID 0x3F
    on vendor usage page 0xFF00 (06 00 FF 09 01 A1 01 85 3F)."""
    sig = bytes.fromhex('0600ff0901a101853f')
    for itf in interfaces(dev['path']):
        for h in itf['hidraw']:
            if sig in bytes.fromhex(h['report_descriptor']):
                return h['node']
    return None


def open_hidraw(node, wait=5.0):
    """Open a hidraw node, waiting for udev to apply its permissions after (re)enumeration."""
    t0 = time.time()
    while True:
        try:
            return os.open(node, os.O_RDWR)
        except (PermissionError, FileNotFoundError):
            if time.time() - t0 > wait:
                raise SystemExit('no permission for %s: install 50-gmk68flash.rules (see README) or run as root' % node)
            time.sleep(0.2)


def wait_for(pred, timeout, what):
    t0 = time.time()
    while time.time() - t0 < timeout:
        r = pred()
        if r:
            return r
        time.sleep(0.2)
    raise SystemExit('timed out waiting for %s' % what)


# ---------------------------------------------------------------------------------------------
# stage 1 operations
# ---------------------------------------------------------------------------------------------
def send_cmd(node, cmd, delay_ms=100, read_timeout=1.0):
    pkt = cmd_packet(cmd, struct.pack('<H', delay_ms))
    rep = hid_report(transport_frame(pkt))
    fd = open_hidraw(node)
    try:
        os.write(fd, rep)
        t0 = time.time()
        while time.time() - t0 < read_timeout:
            r, _, _ = select.select([fd], [], [], read_timeout)
            if not r:
                break
            data = os.read(fd, 256)
            if data[:1] != bytes([REPORT_ID]):
                continue                         # some other report on the same interface
            kind, info = parse_reply(data)
            if kind == 'ack':
                continue
            return kind, info
        return 'no-reply', None
    finally:
        os.close(fd)


def firmware_device(args):
    devs = [d for d in usb_devices() if d['mode'] == 'firmware']
    if args.pid:
        devs = [d for d in devs if d['pid'] == args.pid]
    if not devs:
        raise SystemExit('no keyboard in firmware mode found (looked for %s)' %
                         ', '.join('36b0:%04x' % p for p in APP_PIDS))
    if len(devs) > 1:
        raise SystemExit('more than one keyboard found; pass --pid')
    d = devs[0]
    node = find_cmd_hidraw(d)
    if not node:
        raise SystemExit('%s: no HID interface with report ID 0x3F (is usbhid bound?)' % d['sysname'])
    return d, node


def report_cmd_result(kind, info, cmd_name):
    if kind == 'cmd-status':
        cmd, st, txt = info
        print('  firmware answered %s: %s' % (cmd_name, txt))
        return st == 0
    if kind == 'no-reply':
        print('  no reply (the device may already be switching)')
        return True
    print('  unexpected reply: %s %s' % (kind, info))
    return False


def enter_bootloader(args):
    d, node = firmware_device(args)
    print('%s %s via %s: jump to USB bootloader' % (d['sysname'], APP_PIDS[d['pid']], node))
    if not report_cmd_result(*send_cmd(node, CMD_JUMP_BOOT, args.delay), 'jump-to-bootloader'):
        raise SystemExit('firmware refused the command')
    wait_for(lambda: not any(x['path'] == d['path'] and x['mode'] == 'firmware' for x in usb_devices()),
             10, 'the firmware to disconnect')
    bl = wait_for(lambda: [x for x in usb_devices() if x['mode'] in ('vendor-bootloader', 'rom-isp')],
                  15, 'a bootloader to enumerate')[0]
    print('bootloader: %s %04x:%04x "%s" "%s"' % (bl['sysname'], bl['vid'], bl['pid'], bl['manufacturer'], bl['product']))
    return bl


# ---------------------------------------------------------------------------------------------
# stage 2: INGCHIPS USB download protocol (port of icsdw916.intf_usb, INGCHIPS SDK)
# ---------------------------------------------------------------------------------------------
class IngUsb:
    OUT_EP, IN_EP, MPS, TIMEOUT = 0x01, 0x82, 64, 2000
    PAGE, SECTOR = 256, 4096
    ACK = b'#$ack'

    def __init__(self, info):
        try:
            import usb.core
            import usb.util
        except ImportError:
            raise SystemExit('stage 2 needs pyusb: pip install pyusb (and libusb-1.0 from your distribution)')
        self.usb = usb
        self.dev = usb.core.find(idVendor=info['vid'], idProduct=info['pid'],
                                 custom_match=lambda x: x.bus == info['busnum'] and x.address == info['devnum'])
        if self.dev is None:
            raise SystemExit('bootloader device vanished')
        try:
            if self.dev.is_kernel_driver_active(0):
                self.dev.detach_kernel_driver(0)
        except (NotImplementedError, usb.core.USBError):
            pass

    def close(self):
        self.usb.util.dispose_resources(self.dev)

    def _cmd(self, cmd, res_size=64, next_size=64, addr=0, size=0, data=None):
        buf = bytearray(64)
        buf[0:7] = cmd
        struct.pack_into('<IIII', buf, 16, res_size, next_size, addr, size)
        if self.dev.write(self.OUT_EP, bytes(buf), self.TIMEOUT) != self.MPS:
            raise IOError('short write')
        if data is not None:
            self.dev.write(self.OUT_EP, data.ljust(size, b'\0'), self.TIMEOUT)
        rsp = bytes(self.dev.read(self.IN_EP, res_size, self.TIMEOUT))
        return rsp[:5], rsp[64:]

    @staticmethod
    def roundup(x, y):
        return -(-x // y) * y

    def handshake(self):
        """Read-only identification: '#$holdd' must be ACKed, '#$state' must answer lck/ulk."""
        try:
            r1, _ = self._cmd(b'#$holdd')
            r2, _ = self._cmd(b'#$state')
        except Exception as e:                    # noqa: BLE001 (any USB error = not this protocol)
            return None, 'no answer (%s)' % e
        if r1 != self.ACK or r2 not in (b'#$lck', b'#$ulk'):
            return None, 'unexpected answers %r %r' % (r1, r2)
        return (r2 == b'#$lck'), 'ok'

    def set_flash_qspi(self):
        self._cmd(b'#$hello', 64, 64 + 2)
        return self._cmd(b'#$fshst', 64, 64, 0, 2, (0x0200).to_bytes(4, 'little'))[0] == self.ACK

    def erase_sector(self, addr):
        return self._cmd(b'#$stera', 64, 64, addr, 0)[0] == self.ACK

    def read_page(self, addr):
        return self._cmd(b'#$fsh2u', self.PAGE + 64, 64, addr, self.PAGE)[1]

    def write(self, addr, data, progress):
        n = len(data)
        nxt = min(n, self.SECTOR)
        if self._cmd(b'#$u2fsh', 64, self.roundup(nxt, 256) + 64)[0] != self.ACK:
            return False
        off = 0
        while off < n:
            seg = min(n - off, self.SECTOR)
            rest = n - off - seg
            nxt = self.roundup(min(rest, self.SECTOR), 256) + 64 if rest else 64
            if self._cmd(b'#$u2fsh', 64, nxt, addr + off, self.roundup(seg, 256), data[off:off + seg])[0] != self.ACK:
                return False
            off += seg
            progress('write', off, n)
        return True

    def launch(self):
        buf = bytearray(64)
        buf[0:7] = b'#$j2fsh'
        struct.pack_into('<II', buf, 16, 64, 64)
        self.dev.write(self.OUT_EP, bytes(buf), self.TIMEOUT)


class IngUart:
    """The ROM loader's UART download mode (GPIO0 high and GPIO15 low at reset), per icsdw916.intf_uart and
    flash_dump.py in the INGCHIPS SDK: 115200 8N1; after reset the ROM sends 'UartBurnStart916\\n'; commands are
    7 ASCII bytes plus arguments; answers are 6 bytes ('#$ack\\n', '#$lck\\n', ...); '#$fsh2u' + address returns one
    256-byte page with no framing. UART0 is TX = GPIO2, RX = GPIO3 (SDK example mesh-light)."""
    PAGE = 256
    HELLO = b'UartBurnStart916\n'

    def __init__(self, port):
        self.port = port
        self.fd = os.open(port, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
        a = termios.tcgetattr(self.fd)
        a[0] = 0                                             # iflag: raw
        a[1] = 0                                             # oflag
        a[2] = termios.CS8 | termios.CREAD | termios.CLOCAL  # 8N1, no flow control
        a[3] = 0                                             # lflag: raw
        a[4] = a[5] = termios.B115200
        a[6][termios.VMIN], a[6][termios.VTIME] = 0, 0
        termios.tcsetattr(self.fd, termios.TCSANOW, a)
        termios.tcflush(self.fd, termios.TCIOFLUSH)

    def close(self):
        os.close(self.fd)

    def _read(self, n, timeout):
        buf, end = bytearray(), time.time() + timeout
        while len(buf) < n:
            left = end - time.time()
            if left <= 0 or not select.select([self.fd], [], [], left)[0]:
                break
            buf += os.read(self.fd, n - len(buf))
        return bytes(buf)

    def wait_hello(self, timeout):
        """Wait for the ROM's hello. Returns (True, b'') or (False, whatever else arrived)."""
        acc, end = b'', time.time() + timeout
        while time.time() < end:
            acc = (acc + self._read(1, max(0.0, min(0.5, end - time.time())))) [-4096:]
            if acc.endswith(self.HELLO):
                time.sleep(0.05)
                termios.tcflush(self.fd, termios.TCIFLUSH)
                return True, b''
        return False, acc

    def _cmd(self, cmd, n=6, timeout=1.0):
        termios.tcflush(self.fd, termios.TCIFLUSH)
        os.write(self.fd, cmd)
        termios.tcdrain(self.fd)
        return self._read(n, timeout)

    def handshake(self):
        """Read-only: '#$state' must answer lck/ulk."""
        r = self._cmd(b'#$state')
        if r[:5] not in (b'#$lck', b'#$ulk'):
            return None, 'unexpected answer %r' % r
        return r[:5] == b'#$lck', 'ok'

    def read_page(self, addr):
        return self._cmd(b'#$fsh2u' + addr.to_bytes(4, 'little'), self.PAGE, 2.0)


# ---------------------------------------------------------------------------------------------
# stage 2, vendor bootloader 36b0:33FF (IAP over [Transport]), decoded from the vendor updater
# "MANBUMAO M68-机械键盘-V102.exe" (FUN_14000d1f0 state machine, FUN_14000d070 block builder,
# FUN_14000c6b0 / FUN_14000c420 pack sender, FUN_14000c7a0 reply parser, FUN_14000c2d0 init):
#   0xA0 header : payload = the 128-byte update header                     (133-byte message, 3 packs)
#   0xA1 block  : payload = block# u16 LE (0xFFFF = last) | offset u32 LE | data (block size = header[0x42])
#   0xA4 finish : payload = delay_ms u16 LE (updater: switchDelay = 1000); the bootloader then starts the app
#   every pack is answered with one report: a pack ACK, or after the last pack the reply
#   B0 status cmd len u16 ... crc. Updater timeouts: readAck 5000 ms, searchDevice 8000 ms.
# ---------------------------------------------------------------------------------------------
IAP_HEADER, IAP_BLOCK, IAP_FINISH = 0xA0, 0xA1, 0xA4
IAP_STATUS = {**CMD_STATUS, **{
    0xE0: 'invalid cmd', 0xE3: 'block number error', 0xE4: 'block size error', 0xE5: 'write offset error',
    0xE6: 'read offset error', 0xE8: 'flash operation failed', 0xE9: 'condition not satisfied',
    0xF0: 'header: upgradeFlag', 0xF1: 'header: chipID', 0xF2: 'header: itemInfo', 0xF3: 'header: HW version',
    0xF4: 'header: SW version', 0xF5: 'header: CHECK INFO', 0xF6: 'header: BLOCK INFO', 0xF7: 'header: upgrade type',
    0xF8: 'header: encrypt', 0xF9: 'header: headerCRC', 0xFA: 'header: load address', 0xFB: 'header: bin size'}}
PACK_MAX = 56


def transport_packs(msg: bytes):
    """Split a [CMD] message into [Transport] frames as the vendor updater does (FUN_14000c6b0)."""
    n = (len(msg) - 1) // PACK_MAX + 1
    for i in range(n):
        chunk = msg[i * PACK_MAX:(i + 1) * PACK_MAX]
        pnum = (n - 1 - i) | (0x8000 if i == 0 else 0)
        f = bytes([0xAA, 0x00]) + struct.pack('<HH', pnum, len(chunk)) + chunk
        yield f + bytes([bcc(f[1:])])


def iap_messages(header: bytes, img: bytes, finish_delay=1000):
    """The full message sequence of one update, as (description, message)."""
    bs = int.from_bytes(header[0x42:0x44], 'little')
    yield 'header', cmd_packet(IAP_HEADER, header)
    count = -(-len(img) // bs)
    for i in range(count):
        data = img[i * bs:(i + 1) * bs]
        num = 0xFFFF if i == count - 1 else i
        yield 'block %d/%d' % (i + 1, count), cmd_packet(IAP_BLOCK, struct.pack('<HI', num, i * bs) + data)
    yield 'finish', cmd_packet(IAP_FINISH, struct.pack('<H', finish_delay))


class VendorIap:
    def __init__(self, node, timeout=5.0):
        self.timeout = timeout
        self.fd = open_hidraw(node)
        self._drain()

    def close(self):
        os.close(self.fd)

    def _drain(self):
        while select.select([self.fd], [], [], 0)[0]:
            os.read(self.fd, 256)

    def _read(self):
        r, _, _ = select.select([self.fd], [], [], self.timeout)
        if not r:
            raise IOError('no answer within %.1f s' % self.timeout)
        return os.read(self.fd, 256)

    def send(self, msg):
        """Send one message; return (status, cmd) of the reply."""
        packs = list(transport_packs(msg))
        for i, f in enumerate(packs):
            os.write(self.fd, hid_report(f))
            kind, info = parse_reply(self._read())
            last = i == len(packs) - 1
            if kind == 'ack' and not last:
                continue
            if kind == 'cmd-status' and last:
                return info[1], info[0]
            raise IOError('pack %d/%d: unexpected answer %s %s' % (i + 1, len(packs), kind, info))


def flash_vendor(args, bl, node, img, info):
    if 'header' not in info:
        raise SystemExit('the vendor bootloader needs the update file with its 128-byte INGCHIPS header, not a raw image')
    if info['block_size'] != 256 or info['block_count'] != -(-len(img) // 256):
        raise SystemExit('unexpected block layout in header (size %d, count %d)' % (info['block_size'], info['block_count']))
    print('bootloader: %s %04x:%04x "%s" (bcdDevice %s) on %s' % (bl['sysname'], bl['vid'], bl['pid'], bl['product'],
          _read(bl['path'] + '/bcdDevice'), node))
    if not transport_probe(node):
        raise SystemExit('the bootloader does not answer the [Transport] layer; nothing written')
    msgs = list(iap_messages(info['header'], img))
    print('vendor IAP: header + %d blocks of %d bytes + finish' % (len(msgs) - 2, info['block_size']))
    print('the bootloader writes 0x%08X-0x%08X (load address and size from the header)' % (APP_BASE, APP_BASE + len(img) - 1))
    if args.dry_run:
        print('dry run: stopping before the header is sent (the bootloader may erase once it accepts a header)')
        print('replug the keyboard to return to the firmware')
        return
    if not args.yes:
        print('Once the header is accepted, do not unplug the keyboard until this finishes.')
        if input('type "flash" to continue: ').strip() != 'flash':
            raise SystemExit('aborted, nothing written; replug the keyboard to return to the firmware')
    iap = VendorIap(node)
    try:
        for n, (what, msg) in enumerate(msgs):
            try:
                st, cmd = iap.send(msg)
            except IOError as e:
                st, cmd = None, str(e)
            if st != 0:
                why = IAP_STATUS.get(st, 'status 0x%02X' % st) if st is not None else cmd
                if n == 0:
                    raise SystemExit('\nbootloader rejected the header: %s. Nothing was written; replug to return.' % why)
                raise SystemExit('\n%s failed: %s.\nThe app area is incomplete. Do NOT unplug: run the same flash '
                                 'command again (the bootloader is still running).' % (what, why))
            if what.startswith('block'):
                progress('write', n, len(msgs) - 2)
            elif what == 'header':
                print('  header accepted')
        print('  finish accepted; the bootloader starts the new firmware in about 1 s')
    finally:
        iap.close()
    try:
        d = wait_for(lambda: [x for x in usb_devices() if x['mode'] == 'firmware'], 15, 'the keyboard')[0]
        print('keyboard is back as %04x:%04x "%s"' % (d['vid'], d['pid'], d['product']))
    except SystemExit:
        print('the keyboard did not enumerate as firmware within 15 s; check "list"')


def has_ing_bulk(info):
    for itf in interfaces(info['path']):
        addrs = {e['address'].lower(): e['type'] for e in itf['endpoints']}
        if addrs.get('01') == 'Bulk' and addrs.get('82') == 'Bulk':
            return True
    return False


# ---------------------------------------------------------------------------------------------
# image handling
# ---------------------------------------------------------------------------------------------
def load_image(path):
    raw = open(path, 'rb').read()
    info = {}
    if raw[:8] == b'INGCHIPS':
        h, body = raw[:HDR_LEN], raw[HDR_LEN:]
        if crc16_modbus(h[:0x7E]) != int.from_bytes(h[0x7E:0x80], 'big'):
            raise SystemExit('%s: header CRC mismatch' % path)
        size = int.from_bytes(h[0x6E:0x72], 'little')
        load = int.from_bytes(h[0x6A:0x6E], 'little')
        if size != len(body):
            raise SystemExit('%s: header size %d != payload %d' % (path, size, len(body)))
        if crc16_modbus(body) != int.from_bytes(h[0x3E:0x40], 'big'):
            raise SystemExit('%s: payload CRC mismatch' % path)
        info.update(header=h, block_size=int.from_bytes(h[0x42:0x44], 'little'),
                    block_count=int.from_bytes(h[0x44:0x46], 'little'),
                    chip=h[0x09:0x09 + h[0x08]].decode(errors='replace'),
                    project=h[0x19:0x19 + h[0x18]].decode(errors='replace'))
        img = body
    else:
        load, img = APP_BASE, raw
    if load != APP_BASE:
        raise SystemExit('%s: load address 0x%08X, expected 0x%08X' % (path, load, APP_BASE))
    if APP_BASE + len(img) > APP_LIMIT:
        raise SystemExit('%s: image (%d bytes) would overlap the settings area at 0x%08X' % (path, len(img), APP_LIMIT))
    sp, reset = struct.unpack_from('<II', img, 0)
    if not (0x20000000 <= sp <= 0x20020000 and APP_BASE <= reset < APP_BASE + len(img) and reset & 1):
        raise SystemExit('%s: does not look like an app image (SP 0x%08X, reset 0x%08X)' % (path, sp, reset))
    i = img.find(bytes.fromhex('12010002000000') + b'\x40\xb0\x36')
    info['usb_id'] = '36b0:%04x' % struct.unpack_from('<H', img, i + 10)[0] if i >= 0 else 'not found'
    info.update(size=len(img), load=load)
    return img, info


def progress(what, done, total):
    w = 40
    f = w * done // total
    sys.stdout.write('\r  %-6s [%s%s] %6d/%d' % (what, '#' * f, '.' * (w - f), done, total))
    if done >= total:
        sys.stdout.write('\n')
    sys.stdout.flush()


def do_flash(args):
    img, info = load_image(args.file)
    print('image: %s' % args.file)
    print('  %d bytes @ 0x%08X, USB id in image %s%s' % (info['size'], info['load'], info['usb_id'],
          (', chip %s, project %s' % (info['chip'], info['project'])) if 'chip' in info else ''))
    if info['usb_id'] != '36b0:3057':
        print('  WARNING: the image does not enumerate as 36b0:3057')

    bl = [x for x in usb_devices() if x['mode'] in ('vendor-bootloader', 'rom-isp')]
    bl = bl[0] if bl else enter_bootloader(args)

    if not has_ing_bulk(bl):
        node = find_cmd_hidraw(bl)
        if bl['mode'] == 'vendor-bootloader' and node:
            return flash_vendor(args, bl, node, img, info)
        dump = save_probe([bl], args.output or 'gmk68_bootloader_probe.json')
        print('\nThis bootloader has no INGCHIPS bulk interface and no report-ID-0x3F HID interface.')
        print('Nothing was written. Descriptors saved to %s. Replug the keyboard to return to the firmware.' % dump)
        raise SystemExit(2)

    ing = IngUsb(bl)
    try:
        locked, why = ing.handshake()
        if locked is None:
            dump = save_probe([bl], args.output or 'gmk68_bootloader_probe.json')
            print('\nThe bootloader did not answer the INGCHIPS download handshake (%s).' % why)
            print('Nothing was written. Descriptors saved to %s. Replug to return to the firmware.' % dump)
            raise SystemExit(2)
        print('bootloader speaks the INGCHIPS USB download protocol (flash %s)' % ('LOCKED' if locked else 'unlocked'))
        if locked:
            raise SystemExit('flash is read-protected; unlocking erases the chip, so this tool will not do it')
        if not ing.set_flash_qspi():
            raise SystemExit('flash setup (#$fshst) failed')

        # safety: only the app region is touched
        first, last = APP_BASE, APP_BASE + IngUsb.roundup(len(img), IngUsb.SECTOR)
        assert APP_BASE <= first < last <= APP_LIMIT < BOOTLOADER_BASE
        print('will erase 0x%08X-0x%08X (%d sectors) and write %d bytes' % (first, last - 1, (last - first) // 4096, len(img)))
        if args.dry_run:
            print('dry run: stopping before erase')
            return
        if not args.yes:
            if input('type "flash" to continue: ').strip() != 'flash':
                raise SystemExit('aborted, nothing written')

        for i, a in enumerate(range(first, last, IngUsb.SECTOR)):
            if not ing.erase_sector(a):
                raise SystemExit('\nerase failed at 0x%08X; do not unplug, re-run flash' % a)
            progress('erase', i + 1, (last - first) // IngUsb.SECTOR)
        if not ing.write(APP_BASE, img, progress):
            raise SystemExit('\nwrite failed; do not unplug, re-run flash')
        bad = []
        for off in range(0, len(img), IngUsb.PAGE):
            want = img[off:off + IngUsb.PAGE]
            got = ing.read_page(APP_BASE + off)[:len(want)]
            if got != want:
                bad.append(APP_BASE + off)
            progress('verify', min(off + IngUsb.PAGE, len(img)), len(img))
        if bad:
            raise SystemExit('verify failed at %d pages (first 0x%08X); do not unplug, re-run flash' % (len(bad), bad[0]))
        print('written and verified')
        if not args.no_launch:
            ing.launch()
            print('launched; waiting for the keyboard ...')
            try:
                d = wait_for(lambda: [x for x in usb_devices() if x['mode'] == 'firmware'], 15, 'the keyboard')[0]
                print('keyboard is back as %04x:%04x' % (d['vid'], d['pid']))
            except SystemExit:
                print('keyboard did not re-enumerate yet; unplug and replug it')
    finally:
        ing.close()


# ---------------------------------------------------------------------------------------------
# dump: read-only flash backup through the ROM loader
# ---------------------------------------------------------------------------------------------
FLASH_REGIONS = [
    (FLASH_BASE, PLATFORM_BASE, 'boot info'),
    (PLATFORM_BASE, APP_BASE, 'platform (noos_mini)'),
    (APP_BASE, APP_LIMIT, 'app'),
    (APP_LIMIT, 0x02077000, 'settings'),
    (0x02077000, BOOTLOADER_BASE, 'unknown (before bootloader)'),
    (BOOTLOADER_BASE, FLASH_END, 'vendor bootloader'),
]


def do_dump(args):
    start, end = args.start, args.end
    if not (FLASH_BASE <= start < end <= FLASH_END and start % IngUsb.PAGE == 0 and end % IngUsb.PAGE == 0):
        raise SystemExit('--start/--end must be 256-byte aligned within 0x%08X-0x%08X' % (FLASH_BASE, FLASH_END))
    # Read-only: no '#$fshst' (it configures the flash chip, and INGCHIPS's own flash_dump.py reads without it).
    if args.serial:
        ing = IngUart(args.serial)
        print('listening on %s at 115200 baud. Now reset the keyboard into the ROM loader: GPIO0 strap on,' % args.serial)
        print('GPIO15 strap OFF, tap RS to GND. Waiting up to %d s for the ROM\'s hello...' % args.wait)
        ok, got = ing.wait_hello(args.wait)
        if not ok:
            ing.close()
            if got:
                raise SystemExit('no hello, but %d bytes arrived: %r\n(garbage means a wrong baud rate or a noisy '
                                 'line; check GND)' % (len(got), got[-64:]))
            raise SystemExit('nothing arrived: check adapter RX -> GPIO2 (Ins/Del/PgUp column), GND, and the GPIO0 strap')
        print('ROM loader answered on %s' % args.serial)
    else:
        rom = [x for x in usb_devices() if x['mode'] == 'rom-isp']
        if not rom:
            raise SystemExit('no ING916 ROM loader (FFFF:FA2F) present; RECOVERY.md explains how to enter it '
                             '(or use --serial)')
        d = rom[0]
        print('ROM loader: %s %04x:%04x "%s" "%s"' % (d['sysname'], d['vid'], d['pid'], d['manufacturer'], d['product']))
        ing = IngUsb(d)
    try:
        locked, why = ing.handshake()
        if locked is None:
            raise SystemExit('the ROM loader did not answer the INGCHIPS handshake (%s); nothing was read%s' %
                             (why, '\n(over serial: check adapter TX -> GPIO3, the Up/Down column)' if args.serial else ''))
        if locked:
            raise SystemExit('flash is read-protected; nothing was read')
        reads = []
        for n in (1, 2):
            buf = bytearray()
            for a in range(start, end, IngUsb.PAGE):
                page = ing.read_page(a)
                if len(page) < IngUsb.PAGE:
                    raise SystemExit('\nshort read at 0x%08X (%d bytes); nothing was saved' % (a, len(page)))
                buf += page[:IngUsb.PAGE]
                progress('read %d' % n, a + IngUsb.PAGE - start, end - start)
            reads.append(bytes(buf))
    finally:
        ing.close()

    if reads[0] != reads[1]:
        bad = [start + i for i in range(0, end - start, IngUsb.PAGE)
               if reads[0][i:i + IngUsb.PAGE] != reads[1][i:i + IngUsb.PAGE]]
        raise SystemExit('the two reads differ in %d pages (first 0x%08X); nothing was saved' % (len(bad), bad[0]))
    data = reads[0]
    path = args.output or time.strftime('gmk68_flash_0x%08X_%%Y%%m%%d-%%H%%M%%S.bin' % start)
    if os.path.exists(path):
        raise SystemExit('%s exists; not overwriting it' % path)
    with open(path, 'wb') as f:
        f.write(data)
    print('saved %d bytes from 0x%08X to %s' % (len(data), start, path))
    print('sha256 %s' % hashlib.sha256(data).hexdigest())
    for lo, hi, name in FLASH_REGIONS:
        lo, hi = max(lo, start), min(hi, end)
        if lo >= hi:
            continue
        r = data[lo - start:hi - start]
        erased = r.count(0xFF) * 100 // len(r)
        print('  0x%08X-0x%08X %-28s %3d KB, %3d%% 0xFF' % (lo, hi - 1, name, len(r) // 1024, erased))
    i = data.find(bytes.fromhex('12010002000000') + b'\x40\xb0\x36')
    if i >= 0:
        print('  USB device descriptor 36b0:%04x at 0x%08X' % (struct.unpack_from('<H', data, i + 10)[0], start + i))
    print('Unplug the keyboard, remove the strap, and plug it in again to boot the firmware.')


# ---------------------------------------------------------------------------------------------
# list / probe
# ---------------------------------------------------------------------------------------------
def save_probe(devs, path):
    out = []
    for d in devs:
        e = dict(d)
        e['interfaces'] = interfaces(d['path'])
        out.append(e)
    with open(path, 'w') as f:
        json.dump(out, f, indent=2)
    return path


def do_list(args):
    devs = usb_devices()
    if not devs:
        print('no GMK68/P75 keyboard, vendor bootloader or ING916 ROM loader found')
        return
    for d in devs:
        node = find_cmd_hidraw(d) if d['mode'] == 'firmware' else None
        desc = APP_PIDS.get(d['pid'], '') if d['mode'] == 'firmware' else d['mode']
        print('%-10s %04x:%04x  %-20s %s / %s%s' % (d['sysname'], d['vid'], d['pid'], desc, d['manufacturer'],
                                                   d['product'], ('  cmd: ' + node) if node else ''))


def do_probe(args):
    devs = usb_devices()
    if not devs:
        raise SystemExit('nothing to probe')
    print('wrote', save_probe(devs, args.output or 'gmk68_probe.json'))


def do_bootloader(args):
    bl = enter_bootloader(args)
    print('descriptors saved to', save_probe([bl], args.output or 'gmk68_bootloader_probe.json'))
    print('INGCHIPS bulk interface: %s' % ('yes' if has_ing_bulk(bl) else 'no'))
    node = find_cmd_hidraw(bl)
    if node:
        print('vendor [Transport] layer on %s: %s' % (node, 'yes' if transport_probe(node) else 'no answer'))


def do_blprobe(args):
    bl = [x for x in usb_devices() if x['mode'] == 'vendor-bootloader']
    if not bl:
        raise SystemExit('no bootloader (PID 33ff) present; run "bootloader" first')
    node = find_cmd_hidraw(bl[0])
    if not node:
        raise SystemExit('bootloader has no report-ID-0x3F HID interface')
    print('%s: [Transport] layer %s' % (node, 'present' if transport_probe(node, verbose=True) else 'not answering'))


def transport_probe(node, verbose=False):
    """Send frames that any [Transport] implementation rejects before looking at the payload
    (bad BCC, bad header) and check for the matching error replies (codes 6 and 1)."""
    f = bytes([0xAA, 0x00]) + struct.pack('<HH', 0x8000, 1) + b'\0'
    tests = [(f + bytes([bcc(f[1:]) ^ 0xFF]), 'BCC mismatch'), (b'\x55' + f[1:] + bytes([bcc(f[1:])]), 'bad header')]
    fd = open_hidraw(node)
    try:
        for frame, want in tests:
            os.write(fd, hid_report(frame))
            r, _, _ = select.select([fd], [], [], 1.0)
            reply = parse_reply(os.read(fd, 256)) if r else ('no-reply', None)
            if verbose:
                print('  sent frame with %-13s -> %s %s' % (want, *reply))
            if reply != ('transport-error', want):
                return False
        return True
    finally:
        os.close(fd)


# ---------------------------------------------------------------------------------------------
# decode: read a usbmon capture (pcap / pcapng from Wireshark or tcpdump -i usbmonN) of a vendor
# update and print the [Transport]/[CMD] traffic, reassembling multi-pack transfers.
# ---------------------------------------------------------------------------------------------
def _pcap_packets(path):
    raw = open(path, 'rb').read()
    magic = raw[:4]
    if magic in (b'\xd4\xc3\xb2\xa1', b'\x4d\x3c\xb2\xa1'):
        lt = struct.unpack_from('<I', raw, 20)[0]
        off = 24
        while off + 16 <= len(raw):
            ts, tsu, incl, _ = struct.unpack_from('<IIII', raw, off)
            yield lt, ts + tsu / 1e6, raw[off + 16:off + 16 + incl]
            off += 16 + incl
    elif magic == b'\x0a\x0d\x0d\x0a':
        off, ifs = 0, []
        while off + 12 <= len(raw):
            btype, blen = struct.unpack_from('<II', raw, off)
            body = raw[off + 8:off + blen - 4]
            if btype == 1:
                ifs.append(struct.unpack_from('<H', body, 0)[0])
            elif btype == 6:
                iface, th, tl, incl = struct.unpack_from('<IIII', body, 0)
                yield ifs[iface], ((th << 32) | tl) / 1e6, body[20:20 + incl]
            if blen < 12:
                break
            off += blen
    else:
        raise SystemExit('%s: not a pcap/pcapng file' % path)


def _usbmon(lt, pkt):
    """(direction, endpoint, devnum, data) for a submitted/completed interrupt transfer with data."""
    if lt not in (189, 220):
        return None
    hl = 64 if lt == 220 else 48
    ev, xfer, ep, dev = pkt[8], pkt[9], pkt[10], pkt[11]
    data = pkt[hl:]
    if xfer != 1 or not data:                       # 1 = interrupt
        return None
    if ep & 0x80 and ev != ord('C'):
        return None
    if not ep & 0x80 and ev != ord('S'):
        return None
    return ('IN ' if ep & 0x80 else 'OUT'), ep, dev, data


def do_decode(args):
    n = 0
    pend = {}
    for lt, ts, pkt in _pcap_packets(args.capture):
        u = _usbmon(lt, pkt)
        if not u:
            continue
        d, ep, dev, data = u
        if data[:1] != bytes([REPORT_ID]) or len(data) < 8 or data[1] != 0xAA:
            continue
        f = data[1:]
        flags, pnum, ln = f[1], struct.unpack_from('<H', f, 2)[0], struct.unpack_from('<H', f, 4)[0]
        ok = 6 + ln < len(f) and bcc(f[1:6 + ln]) == f[6 + ln]
        p = f[6:6 + ln]
        n += 1
        tag = '%10.4f dev%-3d ep%02x %s' % (ts, dev, ep, d)
        if ln == 0 and not any(f[1:7]):
            if args.verbose:
                print(tag, 'pack ack')
            continue
        if not ok:
            print(tag, 'BAD BCC', f[:24].hex())
            continue
        if flags & 0x40:
            print(tag, 'transport error', TRANSPORT_ERRORS.get(p[0] if p else -1, p.hex()))
            continue
        key = (dev, d)
        if d == 'IN ':                              # device replies are single-pack (it numbers them 0x8001)
            pend[key] = [0, bytearray(p)]
        elif pnum & 0x8000:
            pend[key] = [pnum & 0x7FFF, bytearray(p)]
        elif key in pend:
            pend[key][1] += p
            pend[key][0] = pnum
        else:
            print(tag, 'orphan pack', pnum, p.hex())
            continue
        if pend[key][0] & 0x7FFF:
            continue
        msg = bytes(pend.pop(key)[1])
        if d == 'IN ' and msg[:1] == b'\xb0' and len(msg) >= 3:
            print(tag, 'reply to cmd 0x%02X: %s' % (msg[2], CMD_STATUS.get(msg[1], 'status 0x%02X' % msg[1])),
                  msg[3:-2].hex())
            continue
        crc_ok = len(msg) >= 5 and struct.unpack_from('<H', msg, len(msg) - 2)[0] == crc16_fw(msg[:-2])
        plen = struct.unpack_from('<H', msg, 1)[0] if len(msg) >= 3 else -1
        head = 'cmd 0x%02X len %d%s' % (msg[0], plen, '' if crc_ok else ' (CRC?)') if msg else 'empty'
        body = msg[3:3 + plen] if plen >= 0 else msg
        print(tag, head, body[:args.width].hex() + (' ...' if len(body) > args.width else ''))
    if not n:
        print('no report-ID-0x3F [Transport] traffic found in', args.capture)


# ---------------------------------------------------------------------------------------------
# selftest: model of the firmware's transport_rx() / cmd_handle() (decompiled P75 0x02034378 / 0x0202C614)
# ---------------------------------------------------------------------------------------------
def fw_model(report: bytes):
    if report[0] != REPORT_ID:
        return 'ignored'
    p, n = report[1:], len(report) - 1
    if n < 7:
        return 'transport err 5'
    if p[0] != 0xAA:
        return 'transport err 1'
    if p[1] & 0x80:
        return 'transport err 2'
    if p[1] & 0x40:
        return 'transport err 3'
    ln = struct.unpack_from('<H', p, 4)[0]
    if ln > n - 7:
        return 'transport err 3'
    if bcc(p[1:ln + 6]) != p[ln + 6]:
        return 'transport err 6'
    pnum = struct.unpack_from('<H', p, 2)[0]
    if not pnum & 0x8000:
        return 'transport err 4'
    if pnum & 0x7FFF:
        return 'multi-pack'
    c = p[6:6 + ln]
    if len(c) < 5:
        return 'cmd 0xE7'
    if struct.unpack_from('<H', c, len(c) - 2)[0] != crc16_fw(c[:-2]):
        return 'cmd 0xE2'
    plen = struct.unpack_from('<H', c, 1)[0]
    if plen != len(c) - 5:
        return 'cmd 0xE1'
    if c[0] in (CMD_JUMP_BOOT, CMD_REBOOT):
        if plen != 2:
            return 'cmd 0xE1'
        ms = struct.unpack_from('<H', c, 3)[0]
        return 'cmd 0xE7' if ms > 1000 else ('jump-boot %d ms' % ms if c[0] == CMD_JUMP_BOOT else 'reboot %d ms' % ms)
    return 'cmd 0xE0'


class TransportModel:
    """Stateful model of the firmware's transport_rx() (P75 0x02034378): first pack carries bit 15 and the
    number of packs still to come; each later pack must carry exactly the next expected number; 256-byte buffer."""
    def __init__(self, bufsize=0x100):                 # 0x100 in the app; larger in the bootloader
        self.state, self.expect, self.buf, self.bufsize = 0, 0, b'', bufsize

    def feed(self, frame):
        p, n = frame, len(frame)
        if n < 7 or p[0] != 0xAA or p[1] & 0xC0:
            raise ValueError('bad frame')
        ln, pnum = struct.unpack_from('<H', p, 4)[0], struct.unpack_from('<H', p, 2)[0]
        if ln > n - 7 or bcc(p[1:ln + 6]) != p[ln + 6]:
            raise ValueError('length/BCC')
        if self.state == 0:
            if not pnum & 0x8000:
                raise ValueError('not first pack')
            self.buf = p[6:6 + ln]
            if pnum & 0x7FFF == 0:
                return self.buf
            self.state, self.expect = 1, (pnum & 0x7FFF) - 1
            return None
        if pnum & 0x8000:
            raise ValueError('repeat first pack')
        if pnum & 0x7FFF != self.expect:
            raise ValueError('pack num error')
        self.buf += p[6:6 + ln]
        if len(self.buf) > self.bufsize:
            raise ValueError('buffer overflow')
        if pnum == 0:
            self.state = 0
            return self.buf
        self.expect -= 1
        return None

    def feed_all(self, frames):
        out = None
        for f in frames:
            out = self.feed(f)
        return out


def fw_reply(cmd, status):
    """The reply the firmware builds in cmd_handle()."""
    body = bytes([0xB0, status, cmd, 0, 0])
    pl = body + struct.pack('<H', crc16_fw(body))
    f = bytes([0xAA, 0x80]) + struct.pack('<HH', 0x8001, len(pl)) + pl
    return (bytes([REPORT_ID]) + f + bytes([bcc(f[1:])])).ljust(64, b'\0')


def do_selftest(args):
    ok = True

    def check(name, got, want):
        nonlocal ok
        good = got == want
        ok &= good
        print('  %-44s %s' % (name, 'ok' if good else 'FAIL: %r != %r' % (got, want)))

    # CRC: INGCHIPS calc_crc_16 table algorithm (icsdw.py / firmware 0x02034EFE), tables generated here
    hi, lo = [], []
    for i in range(256):
        c = i
        for _ in range(8):
            c = (c >> 1) ^ 0xA001 if c & 1 else c >> 1
        lo.append(c >> 8)
        hi.append(c & 0xFF)

    def crc_tab(d):
        h = l = 0xFF
        for b in d:
            i = h ^ b
            h, l = l ^ hi[i], lo[i]
        return (h << 8) | l
    for t in (b'', b'\xc0\x02\x00\x64\x00', bytes(range(57))):
        check('crc16_fw == table algorithm (%d bytes)' % len(t), crc16_fw(t), crc_tab(t))
    # optional: compare with the firmware's own tables
    if args.p75 and os.path.exists(args.p75):
        fw = open(args.p75, 'rb').read()
        thi, tlo = fw[0x02039AF5 - APP_BASE:][:256], fw[0x02039BF5 - APP_BASE:][:256]
        check('firmware CRC tables match', (list(thi), list(tlo)), (hi, lo))
    check('jump-to-bootloader accepted', fw_model(hid_report(transport_frame(cmd_packet(CMD_JUMP_BOOT, b'\x64\x00')))),
          'jump-boot 100 ms')
    check('reboot accepted', fw_model(hid_report(transport_frame(cmd_packet(CMD_REBOOT, b'\x00\x00')))), 'reboot 0 ms')
    bad = bytearray(hid_report(transport_frame(cmd_packet(CMD_REBOOT, b'\x00\x00'))))
    bad[9] ^= 1
    check('corrupted frame rejected', fw_model(bytes(bad)), 'transport err 6')
    check('delay > 1000 ms rejected', fw_model(hid_report(transport_frame(cmd_packet(CMD_REBOOT, b'\xe9\x03')))), 'cmd 0xE7')
    check('reply parser', parse_reply(fw_reply(CMD_JUMP_BOOT, 0)), ('cmd-status', (CMD_JUMP_BOOT, 0, 'OK')))
    err = bytes([0xAA, 0xC0, 0x00, 0x80, 0x01, 0x00, 0x06])
    check('transport error parser', parse_reply(bytes([REPORT_ID]) + err + bytes([bcc(err[1:])])),
          ('transport-error', 'BCC mismatch'))
    hdr = open(args.header_file, 'rb').read()[:HDR_LEN] if args.header_file else bytes(0x42) + b'\x00\x01' + bytes(HDR_LEN - 0x44)
    m = list(iap_messages(hdr, bytes(range(256)) * 2 + b'xyz'))
    check('A0 header message is 133 bytes', len(m[0][1]), 133)
    check('A0 packs are 56/56/21 with pack# 0x8002,1,0',
          [(struct.unpack_from('<H', f, 2)[0], len(f) - 7) for f in transport_packs(m[0][1])], [(0x8002, 56), (1, 56), (0, 21)])
    b0 = m[1][1]
    check('A1 first block: len, number, offset', (b0[0], struct.unpack_from('<HHI', b0, 1)), (0xA1, (262, 0, 0)))
    b2 = m[3][1]
    check('A1 last block: number 0xFFFF, offset 512, 3 bytes', (struct.unpack_from('<HHI', b2, 1), len(b2)), ((9, 0xFFFF, 512), 14))
    check('A1 CRC bytes = Modbus big-endian', b0[-2:], crc16_modbus(b0[:-2]).to_bytes(2, 'big'))
    check('A4 finish message', m[-1][1][:5], bytes([0xA4, 2, 0, 0xE8, 0x03]))
    msgs = list(iap_messages(hdr, bytes(range(256)) * 2 + b'xyz'))
    got = []
    for _, msg in msgs:
        got.append(TransportModel(bufsize=1 << 16).feed_all(transport_packs(msg)))
    check('all IAP messages reassemble (transport model)', got, [msg for _, msg in msgs])
    check('app-sized model reassembles the jump command',
          TransportModel().feed_all(transport_packs(cmd_packet(CMD_JUMP_BOOT, b'\x64\x00'))),
          cmd_packet(CMD_JUMP_BOOT, b'\x64\x00'))
    print('selftest', 'passed' if ok else 'FAILED')
    return 0 if ok else 1


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--pid', type=lambda s: int(s, 16), help='keyboard PID in firmware mode (hex), if several')
    ap.add_argument('--delay', type=int, default=100, help='delay in ms before the jump to the bootloader (<= 1000)')
    ap.add_argument('-o', '--output', help='output file for probe data')
    sub = ap.add_subparsers(dest='cmd', required=True)
    sub.add_parser('list')
    sub.add_parser('probe')
    sub.add_parser('bootloader')
    sub.add_parser('blprobe')
    dc = sub.add_parser('decode')
    dc.add_argument('capture', help='pcap/pcapng usbmon capture of a vendor update')
    dc.add_argument('-v', '--verbose', action='store_true')
    dc.add_argument('--width', type=int, default=40, help='payload bytes to show per message')
    dm = sub.add_parser('dump')
    dm.add_argument('--start', type=lambda x: int(x, 16), default=FLASH_BASE, help='first address (hex)')
    dm.add_argument('--end', type=lambda x: int(x, 16), default=FLASH_END, help='end address, exclusive (hex)')
    dm.add_argument('--serial', metavar='TTY', help='use the ROM loader\'s UART mode through a 3.3 V serial adapter '
                    '(e.g. /dev/ttyUSB0) instead of USB')
    dm.add_argument('--wait', type=int, default=120, help='with --serial: seconds to wait for the ROM\'s hello')
    f = sub.add_parser('flash')
    f.add_argument('file')
    f.add_argument('--yes', action='store_true', help='do not ask for confirmation')
    f.add_argument('--dry-run', action='store_true', help='stop after identifying the bootloader')
    f.add_argument('--no-launch', action='store_true', help='stay in the bootloader after writing')
    s = sub.add_parser('selftest')
    s.add_argument('--p75', help='P75_app_0x02027000.bin, to compare CRC tables with the firmware')
    s.add_argument('--header-file', help='an update file, to build the test messages from its header')
    args = ap.parse_args()
    if not 0 <= args.delay <= 1000:
        ap.error('--delay must be 0..1000')
    return {'list': do_list, 'probe': do_probe, 'bootloader': do_bootloader,
            'flash': do_flash, 'dump': do_dump, 'selftest': do_selftest, 'blprobe': do_blprobe, 'decode': do_decode}[args.cmd](args) or 0


if __name__ == '__main__':
    sys.exit(main())
