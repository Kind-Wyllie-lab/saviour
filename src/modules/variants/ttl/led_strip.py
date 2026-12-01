"""
Addressable LED strips (WS2812B / "NeoPixel") on the TTL module's Pi 5,
driven over SPI: plans/ttl-led-strip.md.

The Pi 5's RP1 has no PWM/DMA path for rpi_ws281x, so each strip gets an SPI
bus and the SPI hardware shapes the 800 kHz waveform: every data bit is four
SPI bits at 3.2 MHz (0 -> 1000, 1 -> 1100: high 312 / 625 ns of 1.25 us),
followed by a low tail longer than the strip's latch time. Only MOSI carries
the data; the bus's clock (and any CS/MISO pins its overlay claims) can't be
TTL pins.

Config (``ttl.led_strips.<name>``)::

    {"bus": "spi0", "count": 60, "order": "GRB", "label": "Left cue light",
     "mock": false}

``bus`` is a key of ``BUSES`` (the overlay line it needs is in the table and
on the TTL card); ``order`` is the strip's byte order (WS2812B: GRB);
``mock`` runs the strip without hardware (frames recorded, not sent).
"""

from __future__ import annotations

import os
import threading
import time

# 3.2 MHz: four SPI bits a data bit. The RP1 divides its 200 MHz SPI clock by
# an even number, so it runs at 3.125 or 3.23 MHz: 1.24-1.28 us a bit, inside
# WS2812B's 1.25 +/- 0.6 us.
SPI_HZ = 3_200_000
# Low tail after the data: 140 bytes = 350 us, past the newer WS2812B's
# 280 us latch (the older ones need 50 us). A zero byte goes first too, so the
# first bit isn't shaped by whatever MOSI idled at.
_TAIL = bytes(140)
_HEAD = bytes(1)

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
ORDERS = ("GRB", "RGB", "BRG", "RBG", "GBR", "BGR")
MAX_COUNT = 1000

# One SPI byte for two data bits (high nibble first): 0 -> 1000, 1 -> 1100.
_NIBBLE = {0b00: 0x88, 0b01: 0x8C, 0b10: 0xC8, 0b11: 0xCC}
_ENCODE = [bytes(_NIBBLE[(b >> s) & 0b11] for s in (6, 4, 2, 0)) for b in range(256)]

_SPIDEV_BUFSIZ = "/sys/module/spidev/parameters/bufsiz"


def encode(pixels: list[tuple[int, int, int]], order: str = "GRB") -> bytes:
    """The SPI bytes for *pixels* ([(r, g, b)], 0-255) in the strip's byte
    *order*: head, 12 bytes an LED, latch tail."""
    idx = ["RGB".index(ch) for ch in order]
    out = bytearray(_HEAD)
    for px in pixels:
        for i in idx:
            out += _ENCODE[px[i]]
    out += _TAIL
    return bytes(out)


def spidev_bufsiz(path: str = _SPIDEV_BUFSIZ) -> int | None:
    """The spidev driver's largest single transfer (bytes), or None if unknown."""
    try:
        with open(path) as f:
            return int(f.read().strip())
    except (OSError, ValueError):
        return None


def validate_config(name: str, cfg) -> list[str]:
    """Problems with one ``ttl.led_strips`` entry (empty = fine)."""
    if not isinstance(cfg, dict):
        return [f"LED strip {name!r}: settings must be an object"]
    problems = []
    if cfg.get("bus") not in BUSES:
        problems.append(f"LED strip {name!r}: bus must be one of "
                        f"{', '.join(BUSES)} (got {cfg.get('bus')!r})")
    count = cfg.get("count")
    if isinstance(count, bool) or not isinstance(count, int) \
            or not 1 <= count <= MAX_COUNT:
        problems.append(f"LED strip {name!r}: count must be 1-{MAX_COUNT} LEDs "
                        f"(got {count!r})")
    if cfg.get("order", "GRB") not in ORDERS:
        problems.append(f"LED strip {name!r}: order must be one of "
                        f"{', '.join(ORDERS)} (got {cfg.get('order')!r})")
    return problems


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


def decode(data: bytes, order: str = "GRB") -> list[tuple[int, int, int]]:
    """encode() backwards (for tests and the mock): [(r, g, b)]."""
    body = data[len(_HEAD):len(data) - len(_TAIL)]
    rev = {v: k for k, v in _NIBBLE.items()}
    vals = []
    for i in range(0, len(body), 4):
        b = 0
        for byte in body[i:i + 4]:
            b = (b << 2) | rev[byte]
        vals.append(b)
    idx = ["RGB".index(ch) for ch in order]
    out = []
    for i in range(0, len(vals), 3):
        rgb = [0, 0, 0]
        for j, k in enumerate(idx):
            rgb[k] = vals[i + j]
        out.append(tuple(rgb))
    return out


class LedStrip:
    """One strip: its current colors and the driver that shows them."""

    def __init__(self, name: str, cfg: dict, *, driver=None):
        self.name = name
        self.bus = cfg["bus"]
        self.count = int(cfg["count"])
        self.order = cfg.get("order", "GRB")
        self.label = (cfg.get("label") or "").strip()
        self.mock = bool(cfg.get("mock", False))
        self.device = BUSES[self.bus]["device"]
        self.pixels: list[tuple[int, int, int]] = [(0, 0, 0)] * self.count
        self._lock = threading.Lock()
        frame_bytes = len(encode([(0, 0, 0)] * self.count, self.order))
        if driver is None:
            driver = MockDriver(self.device) if self.mock else SpiDriver(self.device)
        bufsiz = getattr(driver, "bufsiz", None)
        if bufsiz is not None and frame_bytes > bufsiz:
            driver.close()
            raise ValueError(
                f"LED strip {name!r}: {self.count} LEDs need {frame_bytes} bytes in "
                f"one SPI transfer, over spidev's {bufsiz}: add "
                f"'spidev.bufsiz=65536' to /boot/firmware/cmdline.txt and reboot")
        self.driver = driver
        self.last_shown_ns: int | None = None

    def set(self, first: int, last: int | None, rgb: tuple[int, int, int]) -> None:
        """LEDs *first*..*last* (from 1, inclusive; None = to the end) to *rgb*;
        shown on the next show()."""
        hi = self.count if last is None else min(last, self.count)
        with self._lock:
            for i in range(max(first, 1) - 1, hi):
                self.pixels[i] = rgb

    def fill(self, rgb: tuple[int, int, int]) -> None:
        self.set(1, None, rgb)

    def load(self, pixels: list[tuple[int, int, int]]) -> None:
        with self._lock:
            self.pixels = list(pixels[:self.count]) + \
                [(0, 0, 0)] * max(0, self.count - len(pixels))

    def show(self) -> int:
        """Send the current colors; returns time.time_ns() when the write
        returned (the LEDs latch the new colors within the tail, 350 us)."""
        with self._lock:
            data = encode(self.pixels, self.order)
        self.driver.write(data)
        self.last_shown_ns = time.time_ns()
        return self.last_shown_ns

    def lit(self) -> int:
        """How many LEDs are on."""
        with self._lock:
            return sum(1 for p in self.pixels if p != (0, 0, 0))

    def close(self) -> None:
        self.driver.close()
