# LED strips on the TTL module

Status: built 2026-12-01 (backend, protocol action, designer, TTL card tab);
**not yet on hardware**. Two strips wanted on the rig, in frame on the video.

## Why the TTL module, not a new module

LED cues are part of the session protocol the TTL module already runs: same
PTP-clocked runner, resume after a re-arm, lateness accounting, protocol
record, designer lines. A separate module would duplicate all of it for
hardware on the same Pi. The strips are optional (`ttl.led_strips` empty by
default), so TTL modules without strips are unchanged.

## How it works

- **Driver** (`src/modules/variants/ttl/led_strip.py`): WS2812B over SPI.
  The Pi 5's RP1 has no PWM/DMA path for `rpi_ws281x`, so each data bit is
  four SPI bits at 3.2 MHz (0 → `1000`, 1 → `1100`), a zero head byte and a
  350 µs low tail (past the newer WS2812B's 280 µs latch). One `spidev`
  transfer per frame: chunked transfers could latch mid-frame, so a frame
  over `spidev.bufsiz` (4096 bytes ≈ 329 LEDs) is refused with the
  `cmdline.txt` fix. `MockDriver` keeps frames instead (`mock: true`).
- **Buses**: one strip per SPI bus. `BUSES` lists device, data GPIO, every
  GPIO the overlay claims (none may be a TTL pin; checked) and the
  `config.txt` lines: spi0 (data GPIO 10; `dtparam=spi=on`,
  `dtoverlay=spi0-1cs,no_miso`), spi1 (GPIO 20; claims 18-21, clashes with
  the default experiment-clock pin 19), spi3 (GPIO 6; `spi3-1cs-pi5`), spi5
  (GPIO 14; `spi5-1cs-pi5`). Nothing edits `config.txt`: a missing device is
  a failed ready check naming the lines to add.
- **Config** (`ttl.led_strips.<name>`): `bus`, `count`, `order` (GRB),
  `label`, `mock`. The module reports open strips and why others aren't
  open in the `led_strip_status` runtime section (sidecar, not a setting).
- **Protocol action** `leds` (`src/shared/session_protocol.py` + JS twin,
  fixtures shared): `strip`/`strips`, `color` `#rrggbb`, `brightness` 0-1,
  `first`/`last` (from 1, inclusive; default the whole strip),
  `duration_s` (then off, not restored). A step may not change LEDs a step
  with a duration still holds (error, like overlapping pulses). Mapped to
  the TTL module (`ACTION_TYPE`), so the sound module skips them.
- **Runner**: LED cues run on their own thread (`ttl-leds`, SCHED_FIFO 60,
  below the edge runner's 70), started and joined by the edge runner: a
  60-LED write blocks ~2 ms, which would make pin edges late on one thread.
  Cues at one instant are applied together and each strip written once; the
  time the write returned is logged (the LEDs latch within the 350 µs
  tail). `end_state: all_inactive` turns strips off at the end; stop and
  recording stop always do. Resume replays past cues into the frames.
- **Data**: `<segment>_leds.csv` beside the TTL CSV (rotates with it):
  `Timestamp_nanoseconds,strip,first,last,r,g,b,step,source,late_ms`; the
  `_protocol.json` record gains `led_cues` and `led_strips`.
- **Commands**: `test_led_strip(strip, color, brightness, seconds, first,
  last)` (bench, refused while recording or a protocol test runs),
  `led_strip_status`.
- **UI**: TTL card **LED strips** tab (add/edit, bus with its pins, clash
  and status lines, Light 2 s test, wiring notes with the boot lines);
  Protocol designer: an **LED strips** row in the outputs picker, a line per
  strip with Light LEDs steps (colour, brightness %, LED range, duration),
  timeline bars filled with the step's colour; session check and rig test
  know about strips. Mock strips in `dev:mock` (TTL box).

## Hardware notes (from the design discussion)

- 3.3 V data is below WS2812B's ~3.5 V high threshold at 5 V: a 74AHCT125
  level shifter at 5 V, ~330 Ω series resistor, 1000 µF at the strip.
- Separate 5 V supply (60 mA/LED full white), grounds joined; the PoE HAT
  only for a handful of LEDs.
- **In frame on camera**: any channel below 255 (or brightness < 1) is the
  LEDs' own PWM (~0.4-2 kHz) and can flicker or band at short exposures.
  Use full channels where onsets are read from video; the video then gives
  an independent check of the logged onset times.

## Open

- [ ] Wire two strips to the rig's TTL Pi, add the boot lines, check both
      buses open and the Light test works; confirm the RP1 SPI clock lands at
      ~3.1-3.2 MHz and WS2812B decode is clean (no first-LED glitch).
- [ ] Measure: write time per strip, whether `spidev` releases the GIL
      during the transfer (the extension imports `PyEval_SaveThread`), and
      TTL edge lateness with a strip cue at the same instant as an edge.
- [ ] Onset check from video: a pulse + LED cue at the same `at_s`, compare
      the frame the LEDs light in with the logged times.
- [ ] Pick buses for the rig against its TTL pin map (spi0 + spi3 avoid the
      default pins).
- [ ] Not built: RGBW strips, flashing patterns within one step (use a
      trial block of short steps), per-LED animations.
