# LED strips on the TTL module

Status: built 2026-12-01 (backend, protocol action, designer, TTL card tab);
PIO driver and RGBW added 2026-12-05 after a bench test showed our strip is
RGBW (SK6812-style), not WS2812B (`docs/HARDWARE_NOTES.md` → Addressable
LED strips). **Not yet on a SAVIOUR module**: the PIO path is checked only
against mock strips; the bench test drove the strip by hand. Two strips
wanted on the rig, in frame on the video.

## Why the TTL module, not a new module

LED cues are part of the session protocol the TTL module already runs: same
PTP-clocked runner, resume after a re-arm, lateness accounting, protocol
record, designer lines. A separate module would duplicate all of it for
hardware on the same Pi. The strips are optional (`ttl.led_strips` empty by
default), so TTL modules without strips are unchanged.

## How it works

- **Drivers** (`src/modules/variants/ttl/led_strip.py`), picked per strip
  with `driver`:
  - **`pio`** (default for new strips): the kernel's `ws2812-pio` overlay
    on the RP1's PIO block. Any GPIO 0-27, up to four strips
    (`/dev/leds0`-`3`), RGBW with `rgbw=on`. `PioDriver` keeps the node
    open and writes each frame whole at offset 0 (`os.pwrite`; plain
    `write` if the node turns out to be a stream): 4 bytes an LED, R, G, B,
    W (W dropped by the driver unless `rgbw=on`). Only the data GPIO is
    claimed. The suggested overlay line uses `brightness=255` so the values
    logged are the values sent.
  - **`spi`** (older strips; no `driver` key means `spi`): each data bit is
    four SPI bits at 3.2 MHz (0 → `1000`, 1 → `1100`), a zero head byte and
    a 350 µs low tail (past the newer WS2812B's 280 µs latch and SK6812's
    80 µs). One `spidev` transfer per frame: chunked transfers could latch
    mid-frame, so a frame over `spidev.bufsiz` (4096 bytes ≈ 329 RGB /
    255 RGBW LEDs) is refused with the `cmdline.txt` fix. RGBW orders
    (`GRBW` etc.) send 16 SPI bytes an LED. Buses: spi0 (data GPIO 10;
    `dtparam=spi=on`, `dtoverlay=spi0-1cs,no_miso`), spi1 (GPIO 20; claims
    18-21, clashes with the default experiment-clock pin 19), spi3 (GPIO 6;
    claims 4-7; `spi3-1cs-pi5`), spi5 (GPIO 14; `spi5-1cs-pi5`).
  - `MockDriver` keeps frames instead (`mock: true`), in either format.
- **Checks when opening:** every GPIO a strip claims must be free of TTL
  pins and of other strips (so a PIO strip on GPIO 4 and an spi3 strip
  can't both open), one strip per device node. Nothing edits `config.txt`:
  a missing device is a failed ready check naming the lines to add (for
  PIO, the full overlay line with `num_leds` = the strip's count).
- **Config** (`ttl.led_strips.<name>`): `driver`, then `gpio`, `device`,
  `rgbw` (PIO) or `bus`, `order` (SPI); `count`, `label`, `mock`. The module
  reports open strips (with `driver`, `data_gpio`, `claims`, `rgbw`) and why
  others aren't open in the `led_strip_status` runtime section (sidecar,
  not a setting), plus its bus and PIO tables.
- **Pixels** are (r, g, b, w) throughout; an RGB strip drops w when a
  colour is set, so what is stored, sent and logged agree.
- **Protocol action** `leds` (`src/shared/session_protocol.py` + JS twin,
  fixtures shared): `strip`/`strips`, `color` `#rrggbb`, `white` 0-1
  (RGBW strips' white element; default 0), `brightness` 0-1 (scales colour
  and white), `first`/`last` (from 1, inclusive; default the whole strip),
  `duration_s` (then off, not restored). A step may not change LEDs a step
  with a duration still holds (error, like overlapping pulses). Mapped to
  the TTL module (`ACTION_TYPE`), so the sound module skips them.
- **Runner**: LED cues run on their own thread (`ttl-leds`, SCHED_FIFO 60,
  below the edge runner's 70), started and joined by the edge runner: a
  60-LED SPI write blocks ~2 ms, which would make pin edges late on one
  thread. Cues at one instant are applied together and each strip written
  once; the time the write returned is logged (SPI: the LEDs latch within
  the 350 µs tail; PIO: not yet measured). `end_state: all_inactive` turns
  strips off at the end; stop and recording stop always do. Resume replays
  past cues into the frames (white included).
- **Data**: `<segment>_leds.csv` beside the TTL CSV (rotates with it):
  `Timestamp_nanoseconds,strip,first,last,r,g,b,step,source,late_ms,w`
  (`w` appended last 2026-12-05 so column positions didn't move; 0 on RGB
  strips; -1 on a resume row like r, g, b); the `_protocol.json` record
  gains `led_cues` (with `white`) and `led_strips` (with `driver`, `device`,
  `rgbw`).
- **Commands**: `test_led_strip(strip, color, brightness, seconds, first,
  last, white)` (bench, refused while recording or a protocol test runs),
  `led_strip_status`.
- **UI**: TTL card **LED strips** tab (add/edit; driver PIO/SPI; PIO: data
  GPIO, device, RGBW tick; SPI: bus with its pins and colour order incl.
  RGBW orders; clash and status lines; Light 2 s test with a W % field on
  RGBW strips; wiring notes with the RGB-vs-RGBW signature and the boot
  lines, PIO lines in device order); Protocol designer: an **LED strips**
  row in the outputs picker, a line per strip with Light LEDs steps
  (colour, white % on RGBW strips, brightness %, LED range, duration),
  timeline bars filled with the step's colour plus white; session check and
  rig test know about strips. `dev:mock` TTL box: one SPI RGB strip, one
  PIO RGBW strip.

## Hardware notes

- Full bench findings: `docs/HARDWARE_NOTES.md` → Addressable LED strips.
- 3.3 V data is at or below the ~3.5 V logic-high threshold of WS2812B and
  SK6812 at 5 V (worked on the bench on short leads; don't rely on it): a
  74AHCT125 level shifter at 5 V, ~330 Ω series resistor, 1000 µF at the
  strip.
- Separate 5 V supply (60 mA/LED full white RGB, more with W), grounds
  joined; the PoE HAT only for a handful of LEDs.
- **In frame on camera**: any channel below 255 (or brightness < 1, or an
  overlay `brightness` below 255) is the LEDs' own PWM (~0.4-2 kHz) and can
  flicker or band at short exposures. Use full channels where onsets are
  read from video; the video then gives an independent check of the logged
  onset times. The white element alone at 255 is a clean cue light on RGBW.

## Open

- [ ] On the rig's TTL Pi: add the PIO overlay line(s), check
      `/dev/leds0` opens as root from the module, the strip shows the right
      colours and white (Light test: red, green, blue, W only), and the
      strip is off after stop.
- [ ] Measure on PIO: how long `os.pwrite` to `/dev/ledsN` blocks, and when
      the LEDs latch relative to its return (scope on DIN against a TTL
      edge, or the video onset check below); then say what the logged time
      means for PIO.
- [ ] Check what the `ws2812-pio` driver does with a frame shorter or
      longer than `num_leds` (a `count` that doesn't match the overlay);
      if it's silent, read `num_leds` back (device tree) and refuse a
      mismatch at open.
- [ ] Check that `/dev/ledsN` follows the order of the overlay lines in
      `config.txt` (the UI and error text say it does); and whether the
      node supports `pwrite` (otherwise the driver falls back to `write`).
- [ ] Check what overlay `brightness=0` does (bench notes say pass-through;
      it may mean off). Keep `brightness=255` unless 0 turns out better.
- [ ] Check nothing else on the TTL Pi wants a PIO state machine (four in
      all, one a strip).
- [ ] Onset check from video: a pulse + LED cue at the same `at_s`, compare
      the frame the LEDs light in with the logged times.
- [ ] Pick data GPIOs for the rig against its TTL pin map (GPIO 4 is free of
      the TTL defaults 19, 26; it is inside spi3's pins, so don't mix with
      an spi3 strip).
- [ ] SPI path still unproven on hardware (clock lands at ~3.1-3.2 MHz,
      clean decode, `spidev` and the GIL); lower priority now PIO is the
      default.
- [ ] Not built: flashing patterns within one step (use a trial block of
      short steps), per-LED animations.
