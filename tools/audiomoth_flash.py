#!/usr/bin/env python3
"""Flash AudioMoth firmware from a Raspberry Pi (no Flash App, no laptop).

Reimplements the non-destructive path of Open Acoustic Devices' AudioMoth
Flash App (github.com/OpenAcousticDevices/AudioMoth-Flash-App, MIT):

1. A unit running standard firmware (USB HID 10c4:0002) is asked over HID to
   restart into its serial bootloader (message 0x0A; 0x09 asks whether it
   can). A unit already in the bootloader is used as it is.
2. The bootloader appears as a USB serial port (10c4 or 2544 : 0003). `i`
   reads its version, `u` starts a write that keeps the bootloader, the
   image goes over XMODEM-CRC (128-byte blocks, 0xFF filler), EOF, then `c`
   reads back the CRC of the flashed firmware, which must equal the
   release's "Flash CRC" (or the CRC worked out from the file), and `r`
   boots it.

The destructive write (`d`, which replaces the bootloader) is never used.
If the flash fails, the bootloader is intact: run it again.

    sudo env/bin/python tools/audiomoth_flash.py list
    env/bin/python tools/audiomoth_flash.py download [--out DIR]   # latest USB Microphone
    sudo env/bin/python tools/audiomoth_flash.py flash FIRMWARE.bin --crc 1CB3 --all
    sudo env/bin/python tools/audiomoth_flash.py flash FIRMWARE.bin --device /dev/hidraw0

Needs root for /dev/hidraw*, or the udev rules `saviour-config` writes for a
microphone module (/etc/udev/rules.d/99-audiomoth.rules); pyserial is in the
main env. Stop nothing: the microphone module ignores units that aren't
USB microphones and picks new ones up by itself.

After a flash the unit may not come back on USB until it is power cycled
(seen 2026-12-15 on a Pi 5: it reset and stayed off the bus; a reboot of the
Pi brought it back). The flash itself is checked by the bootloader's CRC
before the reset, so a missing unit afterwards is not a failed flash.

Units on USB Microphone firmware show here as configuration devices
(10c4:0002) while their switch is at USB/OFF; they become microphones
(16d0:06f3) at DEFAULT or CUSTOM.
"""

from __future__ import annotations

import argparse
import glob
import hashlib
import json
import os
import re
import select
import sys
import time
import urllib.request

# -- HID (standard AudioMoth firmware) ---------------------------------------
HID_VID, HID_PID = 0x10C4, 0x0002
MIC_VID, MIC_PID = 0x16D0, 0x06F3
BOOT_IDS = {(0x10C4, 0x0003), (0x2544, 0x0003)}
MSG_GET_VERSION = 0x07
MSG_GET_DESCRIPTION = 0x08
MSG_QUERY_SERIAL_BOOTLOADER = 0x09
MSG_ENTER_SERIAL_BOOTLOADER = 0x0A
HID_PACKET = 64

# -- serial bootloader --------------------------------------------------------
SOH, EOT, ACK = 0x01, 0x04, 0x06
BLOCK = 128
FILLER = 0xFF
PORT_TIMEOUT_S = 1.5
MAX_BLOCK_REPEATS = 10
MAX_FIRMWARE = 256 * 1024 - 0x4000     # bootloader kept: firmware from 0x4000
TOTAL_FLASH = 240 * 1024               # area the bootloader's `c` CRC covers
MIN_BOOTLOADER = 1.02                  # older ones need the Flash App's updater

RELEASES_URL = ("https://api.github.com/repos/OpenAcousticDevices/"
                "AudioMoth-USB-Microphone/releases")


# --------------------------------------------------------------------------- #
# CRCs
# --------------------------------------------------------------------------- #

def crc16_xmodem(data: bytes, crc: int = 0) -> int:
    """CRC-16/XMODEM (poly 0x1021, init 0): the per-block XMODEM CRC."""
    for b in data:
        crc ^= b << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) if crc & 0x8000 else (crc << 1)
            crc &= 0xFFFF
    return crc


def firmware_crc(image: bytes) -> str:
    """The CRC the bootloader's `c` reports for this image once flashed:
    CRC-16/XMODEM of the 240 KB area padded with 0xFF (the Flash App's
    bit-by-bit version with 16 trailing zero bits is the same thing).
    Matches the release's Flash CRC (1.3.4: 1CB3)."""
    padded = image[:TOTAL_FLASH] + bytes([0xFF]) * (TOTAL_FLASH - len(image))
    crc = crc16_xmodem(padded)
    return f"{crc:04X}"


def check_image(image: bytes) -> None:
    if not image or len(image) > MAX_FIRMWARE:
        raise ValueError(f"firmware is {len(image)} bytes; must be 1..{MAX_FIRMWARE}")
    sp = int.from_bytes(image[:4], "little")
    if not 0x20000000 <= sp <= 0x20008000:
        raise ValueError(
            f"not an AudioMoth firmware image (initial stack pointer {sp:#010x} "
            f"is outside SRAM 0x20000000-0x20008000)")


def xmodem_blocks(image: bytes) -> list[bytes]:
    out = []
    for n, i in enumerate(range(0, len(image), BLOCK)):
        data = image[i:i + BLOCK].ljust(BLOCK, bytes([FILLER]))
        bn = (n + 1) & 0xFF
        out.append(bytes([SOH, bn, 0xFF - bn]) + data
                   + crc16_xmodem(data).to_bytes(2, "big"))
    return out


# --------------------------------------------------------------------------- #
# Device discovery (sysfs)
# --------------------------------------------------------------------------- #

def _usb_ids(sysdev: str) -> tuple[int, int] | None:
    """Walk up from a sysfs device to the USB device and read its ids."""
    d = os.path.realpath(sysdev)
    while d != "/":
        v, p = os.path.join(d, "idVendor"), os.path.join(d, "idProduct")
        if os.path.exists(v) and os.path.exists(p):
            return int(open(v).read(), 16), int(open(p).read(), 16)
        d = os.path.dirname(d)
    return None


def _usb_path(sysdev: str) -> str:
    """USB port path (e.g. 1-1.2), stable across a re-enumeration."""
    d = os.path.realpath(sysdev)
    while d != "/":
        if os.path.exists(os.path.join(d, "idVendor")):
            return os.path.basename(d)
        d = os.path.dirname(d)
    return "?"


def hid_units() -> list[dict]:
    units = []
    for h in sorted(glob.glob("/sys/class/hidraw/hidraw*")):
        if _usb_ids(os.path.join(h, "device")) == (HID_VID, HID_PID):
            units.append({"dev": f"/dev/{os.path.basename(h)}",
                          "usb": _usb_path(os.path.join(h, "device"))})
    return units


def bootloader_ports() -> list[dict]:
    ports = []
    for t in sorted(glob.glob("/sys/class/tty/ttyACM*")):
        if _usb_ids(os.path.join(t, "device")) in BOOT_IDS:
            ports.append({"dev": f"/dev/{os.path.basename(t)}",
                          "usb": _usb_path(os.path.join(t, "device"))})
    return ports


def mic_units() -> list[dict]:
    mics = []
    for d in sorted(glob.glob("/sys/bus/usb/devices/*")):
        try:
            ids = (int(open(f"{d}/idVendor").read(), 16),
                   int(open(f"{d}/idProduct").read(), 16))
        except OSError:
            continue
        if ids == (MIC_VID, MIC_PID):
            serial = open(f"{d}/serial").read().strip() if os.path.exists(f"{d}/serial") else "?"
            mics.append({"usb": os.path.basename(d), "serial": serial,
                         "product": open(f"{d}/product").read().strip()})
    return mics


# --------------------------------------------------------------------------- #
# HID
# --------------------------------------------------------------------------- #

def hid_request(dev: str, msg: int, timeout: float = 1.0) -> bytes:
    """One HID exchange: report id 0 + [msg, 0...], reply data[0] == msg."""
    fd = os.open(dev, os.O_RDWR)
    try:
        os.write(fd, bytes([0x00, msg]) + bytes(HID_PACKET - 1))
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            r, _, _ = select.select([fd], [], [], end - time.monotonic())
            if not r:
                break
            data = os.read(fd, HID_PACKET)
            if data and data[0] == msg:
                return data
        raise TimeoutError(f"{dev}: no reply to HID message {msg:#04x}")
    finally:
        os.close(fd)


def hid_describe(dev: str) -> dict:
    info = {}
    try:
        v = hid_request(dev, MSG_GET_VERSION)
        info["firmware_version"] = f"{v[1]}.{v[2]}.{v[3]}"
        d = hid_request(dev, MSG_GET_DESCRIPTION)
        info["firmware"] = d[1:33].split(b"\x00")[0].decode(errors="replace")
        q = hid_request(dev, MSG_QUERY_SERIAL_BOOTLOADER)
        info["can_switch_to_bootloader"] = q[1] == 0x01
    except (OSError, TimeoutError) as e:
        info["error"] = str(e)
    return info


def enter_bootloader(dev: str) -> None:
    for attempt in range(10):
        try:
            r = hid_request(dev, MSG_ENTER_SERIAL_BOOTLOADER)
            if r[1] == 0x01:
                return
            raise RuntimeError(f"{dev} refused to enter the bootloader")
        except (OSError, TimeoutError):
            # The unit may already be resetting; give it a moment.
            time.sleep(0.1 * (attempt + 1))
    raise RuntimeError(f"{dev}: no answer to the bootloader request")


def wait_for_port(usb: str | None, before: set[str], timeout: float = 10.0) -> str:
    """The bootloader's serial port: the one on the same USB port when we
    know it, else the one that wasn't there before."""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        ports = bootloader_ports()
        for p in ports:
            if usb and p["usb"] == usb:
                return p["dev"]
        new = [p["dev"] for p in ports if p["dev"] not in before]
        if len(new) == 1:
            return new[0]
        time.sleep(0.1)
    raise TimeoutError("the bootloader's serial port did not appear within 10 s")


# --------------------------------------------------------------------------- #
# Serial bootloader
# --------------------------------------------------------------------------- #

class Bootloader:
    def __init__(self, port: str, log=print):
        import serial  # pyserial, in the main env
        self.ser = serial.Serial(port, 9600, timeout=PORT_TIMEOUT_S)
        self.log = log
        self.drain()

    def drain(self, quiet_s: float = 0.5, limit_s: float = 10.0) -> None:
        """Read until the line has been quiet for `quiet_s`. The bootloader
        greets the port as it opens, and the tty echoes that back before
        pyserial turns echo off, so the bootloader answers each echoed
        character with '?' for a while (seen 2026-12-15)."""
        end = time.monotonic() + limit_s
        old = self.ser.timeout
        self.ser.timeout = quiet_s
        try:
            while time.monotonic() < end and self.ser.read(256):
                pass
        finally:
            self.ser.timeout = old

    def close(self):
        self.ser.close()

    def _cmd(self, data: bytes, n: int) -> bytes:
        self.ser.reset_input_buffer()
        self.ser.write(data)
        self.ser.flush()
        return self.ser.read(n)

    def version(self) -> tuple[float, str]:
        r = ""
        for _ in range(3):
            r = self._cmd(b"i", 54).decode(errors="replace")
            m = re.search(
                r"BOOTLOADER version ([0-9]\.[0-9]{2}), Chip ID ([0-9A-Z]{16})", r)
            if m:
                return float(m.group(1)), m.group(2)
            self.drain()
        raise RuntimeError(f"unexpected bootloader reply to 'i': {r!r}")

    def crc(self) -> str:
        r = self._cmd(b"c", 18).decode(errors="replace")
        m = re.search(r"CRC: 0000([A-Z0-9]{4})", r)
        if not m:
            raise RuntimeError(f"unexpected bootloader reply to 'c': {r!r}")
        return m.group(1)

    def ready(self) -> None:
        for i in range(7):
            if b"Ready" in self._cmd(b"u", 11):
                return
            time.sleep(0.1 * 2 ** i)
        raise RuntimeError("bootloader never answered Ready to 'u'")

    def send(self, image: bytes, progress=None) -> None:
        blocks = xmodem_blocks(image)
        for n, block in enumerate(blocks):
            for _ in range(MAX_BLOCK_REPEATS):
                if self._cmd(block, 1) == bytes([ACK]):
                    break
            else:
                raise RuntimeError(f"block {n + 1}/{len(blocks)} not acknowledged")
            if progress:
                progress(n + 1, len(blocks))
        if self._cmd(bytes([EOT]), 1) != bytes([ACK]):
            raise RuntimeError("end of transfer not acknowledged")

    def boot(self) -> None:
        self._cmd(b"r", 1)


def flash_port(port: str, image: bytes, expected_crc: str, log=print) -> None:
    bl = Bootloader(port, log)
    try:
        version, chip = bl.version()
        log(f"  bootloader {version:.2f}, chip {chip}")
        if version < MIN_BOOTLOADER:
            raise RuntimeError(
                f"bootloader {version:.2f} needs the Flash App's bootloader "
                f"update first (once per unit); not done by this tool")
        bl.ready()
        last = [0.0]

        def progress(i, n):
            if time.monotonic() - last[0] > 2 or i == n:
                last[0] = time.monotonic()
                log(f"  {i}/{n} blocks")
        bl.send(image, progress)
        got = bl.crc()
        if got != expected_crc:
            raise RuntimeError(
                f"flash CRC {got} does not match the expected {expected_crc}; "
                f"the unit stays in the bootloader, run the flash again")
        log(f"  flash CRC {got} matches")
        bl.boot()
    finally:
        bl.close()


# --------------------------------------------------------------------------- #
# Commands
# --------------------------------------------------------------------------- #

def cmd_list(_args) -> int:
    hid = hid_units()
    for u in hid:
        info = hid_describe(u["dev"])
        print(f"standard firmware  {u['dev']}  usb {u['usb']}  {info}")
    for p in bootloader_ports():
        print(f"in bootloader      {p['dev']}  usb {p['usb']}")
    for m in mic_units():
        print(f"USB microphone     usb {m['usb']}  serial {m['serial']}  {m['product']}")
    if not (hid or bootloader_ports() or mic_units()):
        print("no AudioMoths found")
    return 0


def cmd_download(args) -> int:
    req = urllib.request.Request(RELEASES_URL, headers={"User-Agent": "audiomoth-flash"})
    releases = json.load(urllib.request.urlopen(req, timeout=20))
    rel = next(r for r in releases if not r.get("prerelease") and r.get("assets"))
    asset = rel["assets"][0]
    m = re.search(r"\*\*Flash CRC\*\*: ([A-Z0-9]{4})", rel.get("body") or "")
    data = urllib.request.urlopen(urllib.request.Request(
        asset["browser_download_url"], headers={"User-Agent": "audiomoth-flash"}),
        timeout=60).read()
    digest = (asset.get("digest") or "").removeprefix("sha256:")
    got = hashlib.sha256(data).hexdigest()
    if digest and got != digest:
        print(f"download corrupt: sha256 {got}, release says {digest}", file=sys.stderr)
        return 1
    check_image(data)
    os.makedirs(args.out, exist_ok=True)
    path = os.path.join(args.out, asset["name"])
    with open(path, "wb") as f:
        f.write(data)
    crc = m.group(1) if m else firmware_crc(data)
    print(f"{path}  version {rel['tag_name']}  sha256 {got}  flash CRC {crc}"
          + ("" if m else " (computed; release gives none)"))
    if m and firmware_crc(data) != crc:
        print(f"note: computed CRC {firmware_crc(data)} differs from the release's {crc}")
    return 0


def cmd_flash(args) -> int:
    image = open(args.firmware, "rb").read()
    check_image(image)
    expected = (args.crc or firmware_crc(image)).upper()
    print(f"{args.firmware}: {len(image)} bytes, expected flash CRC {expected}")

    targets = []                       # (hidraw dev or None, usb path, port or None)
    if args.device:
        for u in hid_units():
            if u["dev"] == args.device:
                targets.append((u["dev"], u["usb"], None))
        for p in bootloader_ports():
            if p["dev"] == args.device:
                targets.append((None, p["usb"], p["dev"]))
        if not targets:
            print(f"{args.device} is not an AudioMoth on standard firmware or in the bootloader")
            return 1
    elif args.all:
        targets = ([(u["dev"], u["usb"], None) for u in hid_units()]
                   + [(None, p["usb"], p["dev"]) for p in bootloader_ports()])
    else:
        print("give --device DEV or --all (see `list`)")
        return 1
    if not targets:
        print("no AudioMoth on standard firmware or in the bootloader")
        return 1

    failed = 0
    for hid, usb, port in targets:
        print(f"usb {usb}:")
        try:
            if port is None:
                info = hid_describe(hid)
                print(f"  {info.get('firmware', '?')} {info.get('firmware_version', '?')}")
                if info.get("can_switch_to_bootloader") is False:
                    raise RuntimeError(
                        "this firmware can't switch to the bootloader over USB; "
                        "use the paperclip method (Flash App instructions), then "
                        "run this again")
                before = {p["dev"] for p in bootloader_ports()}
                enter_bootloader(hid)
                port = wait_for_port(usb, before)
                time.sleep(0.5)
            print(f"  bootloader on {port}")
            flash_port(port, image, expected)
            print("  done; the unit restarts on the new firmware")
        except Exception as e:  # noqa: BLE001 -- report each unit, carry on
            failed += 1
            print(f"  FAILED: {e}")
    print(f"{len(targets) - failed}/{len(targets)} flashed")
    if failed < len(targets):
        print("A flashed unit may stay off USB until it is power cycled "
              "(unplug it, or reboot the Pi).")
    return 1 if failed else 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list", help="AudioMoths on USB and what they run")
    d = sub.add_parser("download", help="latest AudioMoth USB Microphone release")
    d.add_argument("--out", default=".")
    f = sub.add_parser("flash", help="flash firmware, keeping the bootloader")
    f.add_argument("firmware")
    f.add_argument("--crc", help="the release's Flash CRC (4 hex digits); "
                                 "worked out from the file when omitted")
    f.add_argument("--device", help="/dev/hidrawN (standard firmware) or "
                                    "/dev/ttyACMn (already in the bootloader)")
    f.add_argument("--all", action="store_true",
                   help="every unit on standard firmware or in the bootloader")
    args = ap.parse_args(argv)
    return {"list": cmd_list, "download": cmd_download, "flash": cmd_flash}[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
