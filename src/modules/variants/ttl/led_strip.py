"""
Addressable LED strips ("NeoPixels": WS2812B RGB, SK6812 RGBW) on the TTL
module's Pi 5: plans/ttl-led-strip.md.

Two ways to drive a strip:

- ``pio`` (preferred): the Pi 5 kernel's ``ws2812-pio`` overlay runs the
  waveform on the RP1's PIO block. Any GPIO 0-27, up to four strips
  (``/dev/leds0``-``/dev/leds3``, numbered in the order of the overlay lines
  in config.txt), RGBW with ``rgbw=on``. A frame is 4 bytes an LED, R, G, B,
  W, the whole strip in one write; the driver reorders them for the wire,
  shapes the bits and latches. Only the data GPIO is claimed.
- ``spi``: each strip gets an SPI bus and the SPI hardware shapes the
  800 kHz waveform: every data bit is four SPI bits at 3.2 MHz (0 -> 1000,
  1 -> 1100: high 312 / 625 ns of 1.25 us, inside both WS2812B and SK6812
  timing), followed by a low tail longer than the strip's latch time. Only
  MOSI carries the data; the bus's clock (and any CS/MISO pins its overlay
  claims) can't be TTL pins.

Config (``ttl.led_strips.<name>``)::

    {"driver": "pio", "gpio": 4, "device": "/dev/leds0", "count": 60,
     "rgbw": true, "label": "Left cue light", "mock": false}
    {"driver": "spi", "bus": "spi0", "count": 60, "order": "GRB",
     "label": "Left cue light", "mock": false}

``driver`` defaults to ``spi`` (strips set up before PIO existed). ``count``
must match the overlay's ``num_leds`` for a PIO strip. ``order`` is an SPI
strip's byte order on the wire (WS2812B: GRB; SK6812 RGBW: GRBW); ``rgbw``
says a PIO strip has a white element (its overlay line needs ``rgbw=on``).
``mock`` runs the strip without hardware (frames recorded, not sent).

Pixels are (r, g, b, w), 0-255; RGB strips drop w.

Signature of a strip read as the wrong kind (bench, 2026-12-05): an RGBW
strip driven with 3 bytes an LED passes "all white" but shows a shifting
multicolour pattern for a solid colour; a wrong RGB order gives a uniform
wrong colour instead.
"""

from __future__ import annotations

import errno
import os
import re
import threading
import time

# 3.2 MHz: four SPI bits a data bit. The RP1 divides its 200 MHz SPI clock by
# an even number, so it runs at 3.125 or 3.23 MHz: 1.24-1.28 us a bit, inside
# WS2812B's 1.25 +/- 0.6 us.
SPI_HZ = 3_200_000
# Low tail after the data: 140 bytes = 350 us, past the newer WS2812B's
# 280 us latch (the older ones need 50 us, SK6812 80 us). A zero byte goes
# first too, so the first bit isn't shaped by whatever MOSI idled at.
_TAIL = bytes(140)
_HEAD = bytes(1)

DRIVERS = ("pio", "spi")

# Each SPI bus a strip can use: device node, the GPIO the strip's data line
# goes to, every GPIO the overlay claims (none of them can be a TTL pin) and
# the /boot/firmware/config.txt lines that enable it (then reboot).
BUSES: dict[str, dict] = {
    "spi0": {"device": "/dev/spidev0.0", "data_gpio": 10, "claims": [8, 10, 11],
             "boot_config": ["dtparam=spi=on", "dtoverlay=spi0-1cs,no_miso"]},
    "spi1": {"device": "/dev/spidev1.0", "data_gpio": 20, "claims": [18, 19, 20, 21],
             "boot_config": ["dtoverlay=spi1-1cs"]},
    "spi3": {"device": "/dev/spidev3.0", "data_gpio": 6, "claims": [4, 5, 6, 7],
             "boot_config": ["dtoverlay=spi3-1cs-pi5"]},
    "spi5": {"device": "/dev/spidev5.0", "data_gpio": 14, "claims": [12, 13, 14, 15],
             "boot_config": ["dtoverlay=spi5-1cs-pi5"]},
}

# PIO strips: the RP1's PIO has four state machines, one a strip.
PIO = {
    "gpios": [0, 27],
    "devices": [f"/dev/leds{i}" for i in range(4)],
}
_PIO_DEVICE = re.compile(r"^/dev/leds[0-3]$")

RGB_ORDERS = ("GRB", "RGB", "BRG", "RBG", "GBR", "BGR")
RGBW_ORDERS = tuple(o + "W" for o in RGB_ORDERS)
ORDERS = RGB_ORDERS + RGBW_ORDERS
MAX_COUNT = 1000

# One SPI byte for two data bits (high nibble first): 0 -> 1000, 1 -> 1100.
_NIBBLE = {0b00: 0x88, 0b01: 0x8C, 0b10: 0xC8, 0b11: 0xCC}
_ENCODE = [bytes(_NIBBLE[(b >> s) & 0b11] for s in (6, 4, 2, 0)) for b in range(256)]

_SPIDEV_BUFSIZ = "/sys/module/spidev/parameters/bufsiz"

OFF = (0, 0, 0, 0)


def _rgbw(px) -> tuple[int, int, int, int]:
    """A pixel as (r, g, b, w): an (r, g, b) gets w = 0."""
    return (px[0], px[1], px[2], px[3] if len(px) > 3 else 0)


def encode(pixels, order: str = "GRB") -> bytes:
    """The SPI bytes for *pixels* ([(r, g, b[, w])], 0-255) in the strip's
    byte *order* (an RGBW order sends w as well): head, 12 (RGB) or 16
    (RGBW) bytes an LED, latch tail."""
    idx = ["RGBW".index(ch) for ch in order]
    out = bytearray(_HEAD)
    for px in pixels:
        px = _rgbw(px)
        for i in idx:
            out += _ENCODE[px[i]]
    out += _TAIL
    return bytes(out)


def decode(data: bytes, order: str = "GRB") -> list[tuple]:
    """encode() backwards (for tests and the mock): [(r, g, b)] for an RGB
    order, [(r, g, b, w)] for an RGBW one."""
    body = data[len(_HEAD):len(data) - len(_TAIL)]
    rev = {v: k for k, v in _NIBBLE.items()}
    vals = []
    for i in range(0, len(body), 4):
        b = 0
        for byte in body[i:i + 4]:
            b = (b << 2) | rev[byte]
        vals.append(b)
    idx = ["RGBW".index(ch) for ch in order]
    n = len(order)
    out = []
    for i in range(0, len(vals), n):
        px = [0] * n
        for j, k in enumerate(idx):
            px[k] = vals[i + j]
        out.append(tuple(px))
    return out


def pio_frame(pixels) -> bytes:
    """A ``ws2812-pio`` frame: R, G, B, W an LED (the driver reorders them
    for the wire and drops W unless the overlay has ``rgbw=on``)."""
    out = bytearray()
    for px in pixels:
        out += bytes(_rgbw(px))
    return bytes(out)


def pio_decode(data: bytes) -> list[tuple[int, int, int, int]]:
    """pio_frame() backwards."""
    return [tuple(data[i:i + 4]) for i in range(0, len(data), 4)]


def pio_boot_line(gpio, count, rgbw: bool) -> str:
    """The config.txt line for a PIO strip. brightness=255: full scale, so
    the values logged are the values sent (any lower value scales every
    channel)."""
    return (f"dtoverlay=ws2812-pio,gpio={gpio},num_leds={count},brightness=255"
            + (",rgbw=on" if rgbw else ""))


def spidev_bufsiz(path: str = _SPIDEV_BUFSIZ) -> int | None:
    """The spidev driver's largest single transfer (bytes), or None if unknown."""
    try:
        with open(path) as f:
            return int(f.read().strip())
    except (OSError, ValueError):
        return None


def driver_of(cfg: dict) -> str:
    """A strip's driver: ``pio`` or ``spi`` (the default, for older settings)."""
    return cfg.get("driver") or "spi"


def is_rgbw(cfg: dict) -> bool:
    """Whether the strip has a white element."""
    if driver_of(cfg) == "pio":
        return bool(cfg.get("rgbw", False))
    return str(cfg.get("order", "GRB")).endswith("W")


def _is_int(x) -> bool:
    return isinstance(x, int) and not isinstance(x, bool)


def validate_config(name: str, cfg) -> list[str]:
    """Problems with one ``ttl.led_strips`` entry (empty = fine)."""
    if not isinstance(cfg, dict):
        return [f"LED strip {name!r}: settings must be an object"]
    problems = []
    driver = driver_of(cfg)
    if driver not in DRIVERS:
        return [f"LED strip {name!r}: driver must be one of {', '.join(DRIVERS)} "
                f"(got {driver!r})"]
    if driver == "spi":
        if cfg.get("bus") not in BUSES:
            problems.append(f"LED strip {name!r}: bus must be one of "
                            f"{', '.join(BUSES)} (got {cfg.get('bus')!r})")
        if cfg.get("order", "GRB") not in ORDERS:
            problems.append(f"LED strip {name!r}: order must be one of "
                            f"{', '.join(ORDERS)} (got {cfg.get('order')!r})")
    else:
        lo, hi = PIO["gpios"]
        gpio = cfg.get("gpio")
        if not _is_int(gpio) or not lo <= gpio <= hi:
            problems.append(f"LED strip {name!r}: gpio must be {lo}-{hi} "
                            f"(got {gpio!r})")
        device = cfg.get("device")
        if not isinstance(device, str) or not _PIO_DEVICE.match(device):
            problems.append(f"LED strip {name!r}: device must be one of "
                            f"{', '.join(PIO['devices'])} (got {device!r})")
        if not isinstance(cfg.get("rgbw", False), bool):
            problems.append(f"LED strip {name!r}: rgbw must be true or false "
                            f"(got {cfg.get('rgbw')!r})")
    count = cfg.get("count")
    if not _is_int(count) or not 1 <= count <= MAX_COUNT:
        problems.append(f"LED strip {name!r}: count must be 1-{MAX_COUNT} LEDs "
                        f"(got {count!r})")
    return problems


def resources(cfg: dict) -> dict:
    """What a (valid) strip uses: driver, device node, data GPIO, every GPIO
    it claims and the config.txt lines it needs."""
    if driver_of(cfg) == "pio":
        return {"driver": "pio", "device": cfg["device"], "data_gpio": cfg["gpio"],
                "claims": [cfg["gpio"]],
                "boot_config": [pio_boot_line(cfg["gpio"], cfg["count"],
                                              is_rgbw(cfg))]}
    bus = BUSES[cfg["bus"]]
    return {"driver": "spi", "device": bus["device"], "data_gpio": bus["data_gpio"],
            "claims": list(bus["claims"]), "boot_config": list(bus["boot_config"])}


class SpiDriver:
    """Writes encoded frames to an spidev node. spidev is imported lazily so
    modules without strips (and tests) never touch it."""

    def __init__(self, device: str):
        import spidev

        bus, dev = (int(x) for x in os.path.basename(device)[len("spidev"):].split("."))
        self._spi = spidev.SpiDev()
        self._spi.open(bus, dev)
        self._spi.max_speed_hz = SPI_HZ
        self._spi.mode = 0
        self.bufsiz = spidev_bufsiz()

    def write(self, data: bytes) -> None:
        # One transfer: split into chunks, the gaps between them could latch
        # the strip mid-frame. LedStrip refuses frames past bufsiz.
        self._spi.writebytes2(data)

    def close(self) -> None:
        try:
            self._spi.close()
        except OSError:
            pass


# The kernel names the nodes in probe order, which is not the order of the
# overlay lines (on ttl_2904, 2026-12-07: the gpio=4 line came first but got
# /dev/leds1). Its log says which GPIO each node drives.
_PIO_LOG_RE = re.compile(r"Instantiated (\d+) LEDs on GPIO (\d+) as (/dev/\S+)")


def parse_pio_log(text: str) -> dict[int, dict]:
    """{gpio: {"device", "count"}} from the ws2812-pio-rp1 probe lines in a
    kernel log (the last line for a GPIO wins)."""
    out: dict[int, dict] = {}
    for count, gpio, device in _PIO_LOG_RE.findall(text or ""):
        out[int(gpio)] = {"device": device, "count": int(count)}
    return out


def kernel_pio_devices() -> dict[int, dict]:
    """The ws2812-pio nodes the running kernel made, by GPIO (this boot's
    kernel log; needs root for dmesg). {} if it can't be read."""
    import subprocess
    for cmd in (["journalctl", "-k", "-b", "-o", "cat", "--no-pager", "-g", "ws2812"],
                ["dmesg"]):
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=5)
        except (OSError, subprocess.SubprocessError):
            continue
        found = parse_pio_log(r.stdout)
        if found:
            return found
    return {}


class PioDriver:
    """Writes R, G, B, W frames to a ``ws2812-pio`` node (/dev/ledsN), kept
    open. Every frame goes in one write at offset 0 (a single byte there
    would set the overlay's brightness instead; a frame is never one byte).

    The kernel driver copies the frame and sends it from a work item; if the
    PIO transfer fails it drops the frame without an error. Writes to
    different strips are spaced by MIN_GAP_S (one frame of 60 RGBW LEDs is
    ~2.4 ms plus the latch) so two transfers aren't started together."""

    MIN_GAP_S = 0.004
    _gap_lock = threading.Lock()
    _last_write = 0.0

    def __init__(self, device: str):
        self._fd = os.open(device, os.O_WRONLY)
        self._positional = True
        self.bufsiz = None

    def write(self, data: bytes) -> None:
        with PioDriver._gap_lock:
            wait = PioDriver._last_write + PioDriver.MIN_GAP_S - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            try:
                self._write(data)
            finally:
                PioDriver._last_write = time.monotonic()

    def _write(self, data: bytes) -> None:
        if self._positional:
            try:
                n = os.pwrite(self._fd, data, 0)
            except OSError as e:
                if e.errno != errno.ESPIPE:
                    raise
                self._positional = False    # a stream device: plain writes
                n = os.write(self._fd, data)
        else:
            n = os.write(self._fd, data)
        if n != len(data):
            raise OSError(f"short write to the LED strip ({n} of {len(data)} bytes)")

    def close(self) -> None:
        try:
            os.close(self._fd)
        except OSError:
            pass


class MockDriver:
    """Keeps every frame written (with its time) instead of sending it."""

    def __init__(self, device: str | None = None, keep: int = 1000):
        self.device = device
        self.frames: list[tuple[int, bytes]] = []
        self.keep = keep
        self.bufsiz = None
        self.closed = False

    def write(self, data: bytes) -> None:
        self.frames.append((time.time_ns(), bytes(data)))
        del self.frames[:-self.keep]

    def close(self) -> None:
        self.closed = True


class LedStrip:
    """One strip: its current colors and the driver that shows them."""

    def __init__(self, name: str, cfg: dict, *, driver=None):
        self.name = name
        self.driver_kind = driver_of(cfg)
        self.count = int(cfg["count"])
        self.rgbw = is_rgbw(cfg)
        self.label = (cfg.get("label") or "").strip()
        self.mock = bool(cfg.get("mock", False))
        res = resources(cfg)
        self.device = res["device"]
        self.data_gpio = res["data_gpio"]
        self.claims = res["claims"]
        if self.driver_kind == "pio":
            self.bus = None
            self.order = "RGBW" if self.rgbw else "RGB"   # what is written
        else:
            self.bus = cfg["bus"]
            self.order = cfg.get("order", "GRB")
        self.pixels: list[tuple[int, int, int, int]] = [OFF] * self.count
        self._lock = threading.Lock()
        if driver is None:
            if self.mock:
                driver = MockDriver(self.device)
            elif self.driver_kind == "pio":
                driver = PioDriver(self.device)
            else:
                driver = SpiDriver(self.device)
        bufsiz = getattr(driver, "bufsiz", None)
        frame_bytes = len(self._frame())
        if self.driver_kind == "spi" and bufsiz is not None and frame_bytes > bufsiz:
            driver.close()
            raise ValueError(
                f"LED strip {name!r}: {self.count} LEDs need {frame_bytes} bytes in "
                f"one SPI transfer, over spidev's {bufsiz}: add "
                f"'spidev.bufsiz=65536' to /boot/firmware/cmdline.txt and reboot")
        self.driver = driver
        self.last_shown_ns: int | None = None

    def _frame(self) -> bytes:
        if self.driver_kind == "pio":
            return pio_frame(self.pixels)
        return encode(self.pixels, self.order)

    def decode_frame(self, data: bytes) -> list[tuple[int, int, int, int]]:
        """A frame this strip's driver was sent, back to (r, g, b, w) pixels
        (w = 0 for an RGB SPI strip): for tests and the mock."""
        if self.driver_kind == "pio":
            return pio_decode(data)
        return [_rgbw(px) for px in decode(data, self.order)]

    def set(self, first: int, last: int | None, color) -> None:
        """LEDs *first*..*last* (from 1, inclusive; None = to the end) to
        *color* ((r, g, b) or (r, g, b, w); an RGB strip drops w); shown on
        the next show()."""
        px = self._own(color)
        hi = self.count if last is None else min(last, self.count)
        with self._lock:
            for i in range(max(first, 1) - 1, hi):
                self.pixels[i] = px

    def fill(self, color) -> None:
        self.set(1, None, color)

    def load(self, pixels) -> None:
        with self._lock:
            self.pixels = [self._own(p) for p in pixels[:self.count]] + \
                [OFF] * max(0, self.count - len(pixels))

    def show(self) -> int:
        """Send the current colors; returns time.time_ns() when the write
        returned (SPI: the LEDs latch the new colors within the tail,
        350 us; PIO: not yet measured)."""
        with self._lock:
            data = self._frame()
        self.driver.write(data)
        self.last_shown_ns = time.time_ns()
        return self.last_shown_ns

    def _own(self, color) -> tuple[int, int, int, int]:
        """*color* as this strip shows it: (r, g, b, w), w = 0 on RGB."""
        px = _rgbw(color)
        return px if self.rgbw else (px[0], px[1], px[2], 0)

    def lit(self) -> int:
        """How many LEDs are on."""
        with self._lock:
            return sum(1 for p in self.pixels if p != OFF)

    def close(self) -> None:
        self.driver.close()


# ---------------------------------------------------------------------------
# Boot config: saviour-config writes the lines the strips need into
# /boot/firmware/config.txt (a managed block) when the Pi becomes a TTL
# module, and on ``saviour-config --apply-led-strips`` after a strip changes.
# ---------------------------------------------------------------------------

BOOT_BLOCK_BEGIN = "# >>> saviour: TTL LED strips (written by saviour-config; edit the strips on the TTL card)"
BOOT_BLOCK_END = "# <<< saviour: TTL LED strips"
_PIO_LINE = re.compile(r"^\s*dtoverlay\s*=\s*ws2812-pio\b")


def boot_lines(strips) -> list[str]:
    """The config.txt lines every valid strip in *strips* (``ttl.led_strips``)
    needs. PIO strips come in /dev/ledsN order: the kernel numbers the
    devices by the order of their overlay lines. Invalid and simulated
    strips are left out (the module reports the invalid ones)."""
    if not isinstance(strips, dict):
        return []
    pio, spi = [], []
    for name, sc in strips.items():
        if validate_config(name, sc) or sc.get("mock"):
            continue
        res = resources(sc)
        if res["driver"] == "pio":
            pio.append((res["device"], res["boot_config"][0]))
        else:
            spi += [ln for ln in res["boot_config"] if ln not in spi]
    return [ln for _, ln in sorted(pio)] + spi


def rewrite_boot_config(text: str, lines: list[str]) -> str:
    """*text* (config.txt) with the managed block replaced by *lines* (no
    block when empty). The block goes last, under ``[all]``. While it
    carries a ws2812-pio line, hand-written ws2812-pio lines elsewhere are
    commented out: they'd take /dev/leds0 and shift every strip's device."""
    out, inside = [], False
    for ln in text.splitlines():
        if ln.strip() == BOOT_BLOCK_BEGIN:
            inside = True
            continue
        if inside:
            if ln.strip() == BOOT_BLOCK_END:
                inside = False
            continue
        out.append(ln)
    if any(_PIO_LINE.match(ln) for ln in lines):
        out = [f"# {ln}  # replaced by the saviour block below"
               if _PIO_LINE.match(ln) else ln for ln in out]
    while out and not out[-1].strip():
        out.pop()
    if lines:
        out += ["", BOOT_BLOCK_BEGIN, "[all]", *lines, BOOT_BLOCK_END]
    return "\n".join(out) + "\n"


def sync_boot_config(strips, boot_txt: str) -> list[str] | None:
    """Write the managed block for *strips* into *boot_txt*; returns the
    lines written, or None when the file already had them."""
    lines = boot_lines(strips)
    with open(boot_txt) as f:
        old = f.read()
    new = rewrite_boot_config(old, lines)
    if new == old:
        return None
    tmp = boot_txt + ".saviour-tmp"
    with open(tmp, "w") as f:
        f.write(new)
    os.replace(tmp, boot_txt)
    return lines


def add_pio_strip(cfg: dict, name: str, gpio: int, count: int, rgbw: bool,
                  label: str = "") -> dict:
    """Put a PIO strip *name* in module config *cfg* (``ttl.led_strips``) on
    the first free /dev/ledsN, and drop a TTL pin on the same GPIO (a pin
    and a strip can't share it). Raises ValueError on bad settings."""
    ttl = cfg.setdefault("ttl", {})
    strips = ttl.get("led_strips")
    if not isinstance(strips, dict):
        strips = ttl["led_strips"] = {}
    used = {sc.get("device") for n, sc in strips.items()
            if n != name and isinstance(sc, dict) and driver_of(sc) == "pio"}
    free = [d for d in PIO["devices"] if d not in used]
    if not free:
        raise ValueError(f"no free PIO device: {len(PIO['devices'])} strips at most")
    sc = {"driver": "pio", "gpio": gpio, "device": free[0], "count": count,
          "rgbw": rgbw, "label": label or name}
    problems = validate_config(name, sc)
    if problems:
        raise ValueError("; ".join(problems))
    strips[name] = sc
    pins = ttl.get("pins")
    if isinstance(pins, dict):
        pins.pop(str(gpio), None)
    return cfg


def _main(argv: list[str]) -> int:
    """CLI for saviour-config (stdlib only, run with the system python3):

    boot-sync CONFIG BOOT_TXT [--none]   write the managed block into BOOT_TXT
                                         from CONFIG's strips (--none: remove
                                         it); exit 3 when the file changed
    add-pio CONFIG NAME GPIO COUNT RGBW [LABEL]
                                         add/replace a PIO strip in CONFIG
    current-pio CONFIG                   "GPIO COUNT RGBW" of the first PIO strip
    """
    import json
    import sys

    def load(path):
        try:
            with open(path) as f:
                return json.load(f)
        except FileNotFoundError:
            return {}

    def strips_of(cfg):
        return (cfg.get("ttl") or {}).get("led_strips") or {}

    cmd = argv[0] if argv else ""
    if cmd == "boot-sync" and len(argv) >= 3:
        strips = {} if "--none" in argv[3:] else strips_of(load(argv[1]))
        lines = sync_boot_config(strips, argv[2])
        if lines is None:
            return 0
        print("\n".join(lines) if lines else "(LED strip lines removed)")
        return 3
    if cmd == "add-pio" and len(argv) >= 6:
        cfg = load(argv[1])
        try:
            add_pio_strip(cfg, argv[2], int(argv[3]), int(argv[4]),
                          argv[5].lower() in ("1", "true", "yes", "on"),
                          argv[6] if len(argv) > 6 else "")
        except ValueError as e:
            print(e, file=sys.stderr)
            return 2
        os.makedirs(os.path.dirname(argv[1]) or ".", exist_ok=True)
        tmp = argv[1] + ".tmp"
        with open(tmp, "w") as f:
            json.dump(cfg, f, indent=4)
        os.replace(tmp, argv[1])
        return 0
    if cmd == "current-pio" and len(argv) >= 2:
        for sc in strips_of(load(argv[1])).values():
            if isinstance(sc, dict) and driver_of(sc) == "pio":
                print(sc.get("gpio"), sc.get("count"),
                      "yes" if sc.get("rgbw") else "no")
                break
        return 0
    print(_main.__doc__, file=sys.stderr)
    return 1


if __name__ == "__main__":
    import sys
    sys.exit(_main(sys.argv[1:]))
