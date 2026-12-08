# TTL module enclosure: fixed connectors and an enclosure profile

Status: **planned, nothing built** (2026-12-07). Hardware design first; the
software part waits until the pin map below is settled on a prototype.

## Goal

A panel-mounted TTL module where the lines every rig needs are **hardwired
and labelled**: sync and recording-marker outputs on BNC, an OPTION BNC whose use you
pick (start pulse, clock, …), one
protected BNC input, NeoPixel outputs. A power bus and screw terminals carry
the rest of the GPIO. The software knows the enclosure: the TTL card shows
connector names ("BNC 1 SYNC", "LED 1") instead of GPIO numbers, and the
hardwired pins can't be given another use.

## Pin map (proposal)

### Hardwired outputs: BNC, buffered to 5 V TTL

| Connector | GPIO | Use (TTL mode) | Notes |
|---|---|---|---|
| BNC 1 SYNC | 26 | Sync line (`pseudorandom`, `system`: open_ephys / neurologger) | Already the base config's sync pin |
| BNC 2 OPTION | 19 | Any output use, picked on the TTL card: start pulse, experiment marker, experiment clock, regular pulses, protocol output, … | Labelled, buffered, but not fixed to one mode. Defaults to experiment clock (`experiment_clock`, 1 s, 75 %), the base config's GPIO 19 setting |
| BNC 3 REC | 5 | Experiment marker (`experiment_marker`, high for the whole recording) | Current marker pin on `ttl_2904` |
| BNC 4 STIM (optional) | 6 | Protocol output (`scheduled`), opto-isolated | The footshock / stimulator trigger; the shocker has its own supply |

### Hardwired input: BNC

| Connector | GPIO | Use | Notes |
|---|---|---|---|
| BNC IN | 16 | Event input (`input`) | 5 V tolerant, protected; opto-isolated variant if the other kit has its own mains earth |

### Hardwired NeoPixel outputs: 3-pin (5 V, DATA, GND), buffered

| Connector | GPIO | Notes |
|---|---|---|
| LED 1 | 4 | As now (`ttl_2904`, 60 RGBW) |
| LED 2 | 17 | |
| LED 3 (optional) | 27 | |
| LED 4 (optional) | 22 | The PIO driver has four state machines: four strips at most |

NeoPixels are kept off GPIO 12/13/18/19 so the hardware PWM channels stay
usable from the terminals. They are also kept off SPI0 (7-11), so an SPI strip
stays possible.

### Front panel

| Item | GPIO | Notes |
|---|---|---|
| Button | 23 | Input: manual event marker (pull-up, debounced in software, `input` mode) |
| Status LED | 24 | "Recording": driven like BNC 3 (`experiment_marker`), or simply wired to BNC 3's buffer output |

### Headers

| Header | Pins | Notes |
|---|---|---|
| I2C | GPIO 2 (SDA), 3 (SCL), 3.3 V, GND | Qwiic / STEMMA QT socket for sensors |
| UART | GPIO 14 (TX), 15 (RX), 3.3 V, GND | 4-pin locking header for serial kit (Arduino, pyControl) |

### Screw terminals (the rest)

GPIO 12, 13 (hardware PWM), 18, 20, 21, 25, plus 22/27 when they aren't LED
outputs and 7-11 if SPI strips will never be used. 5.08 mm pluggable terminal
blocks, a GND every 4th position, labelled by GPIO number (matching the TTL
card). Each pin gets a 220-470 Ω series resistor against shorts and 5 V
mistakes.

### Never brought out

- GPIO 0/1: the HAT ID EEPROM.
- Whatever the PoE HAT uses (fan control on some models): check the chosen
  HAT's pinout before fixing this map.

## Electrical design

- **Output buffers:** two 74AHCT125 (quad, powered at 5 V, TTL-level inputs,
  so 3.3 V drives them cleanly):
  - **U1:** LED 1-4 data, each with ~330 Ω in series at the connector.
  - **U2:** BNC 1-3 and the status LED, each with ~100 Ω in series (for
    driving coax).
  - Non-inverting, so these lines are **active-high** (see the polarity
    point under Software).
- **BNC protection:** TVS/ESD diode on each BNC centre pin. Shells go to
  Pi GND.
- **BNC IN:** 74LVC1G17 at 3.3 V (its inputs are 5 V tolerant), behind 1 kΩ
  series and a TVS. Isolated variant: 6N137 optocoupler with its own pull-up.
- **BNC 4 STIM:** optocoupler output (open collector, or a small SSR),
  isolated from the Pi.
- **Power bus out:** 5 V and 3.3 V on terminals, each behind a ~500 mA
  resettable fuse. The Pi's 3.3 V rail is small, and PoE leaves little spare
  5 V.
- **LED power:** a separate 5 V input (DC barrel or terminal, sized for the
  strips: ~60-80 mA an LED at full white, so ~5 A for 60 RGBW), fused, with
  1000 µF at each LED connector. Its ground joins the Pi's; it never feeds
  the Pi's 5 V.
- **Connectors:**
  - LED outputs: locking 3-pin (JST-SM or GX12 aviation), a type that can't
    be mated with the power or BNC connectors.
  - Coax: panel BNCs.
  - Other GPIO: pluggable terminals.

## Parts list (first prototype)

| Part | Qty | For |
|---|---|---|
| 74AHCT125 (SOIC/DIP) | 2 | LED and BNC output buffers |
| 74LVC1G17 | 1 | BNC IN buffer (or 6N137 for isolated) |
| Optocoupler / small SSR | 1 | BNC 4 STIM (optional) |
| Panel BNC, isolated or not to taste | 4-5 | BNC 1-4, BNC IN |
| TVS diodes (e.g. SMAJ5.0A or ESD arrays) | 5 | BNC lines |
| GX12-3 or JST-SM 3-pin panel connectors | 2-4 | LED 1-4 |
| 1000 µF 10 V electrolytic | 2-4 | One per LED connector |
| 5.08 mm pluggable terminal blocks | ~3 × 8-way | Free GPIO, power bus |
| Resettable fuses (500 mA; LED rail sized to supply) | 3 | 5 V, 3.3 V, LED 5 V |
| DC barrel jack + fuse holder | 1 | LED power input |
| Qwiic socket, 4-pin locking header | 1 each | I2C, UART |
| Momentary button, panel LED | 1 each | Front panel |
| Resistors: 100 Ω, 330 Ω, 220-470 Ω, 1 kΩ | assorted | Series / protection |
| 40-pin header and ribbon, or a carrier PCB over the PoE HAT | 1 | Pi connection |

## Software: an enclosure profile

**Built first (2026-12-08), without a profile:** GPIO 26 and 19 are the
SYNC and OPTION BNC on every TTL module (`bnc` in
`src/shared/ttl_applications.json`). Neither has to be set up, but 26 may
hold only a sync line and 19 only an output use (clock, start pulse,
experiment marker, regular pulses, protocol output, manual); an LED strip
may take neither. `ttl_application.validate` flags anything else, which
fails the module's readiness check. On the card both live on the External
sync tab, each added or removed there and fixed to its pin; the GPIO tab and
the LED strip pickers show them greyed out. The profile below would make
this per enclosure (a bare Pi could free them) and add the other connectors.

1. **Profile file** `src/modules/variants/ttl/enclosures.json`: each enclosure
   (`v1` = the map above) lists its connectors, and each connector gives:
   - its GPIO and label;
   - its kind: `bnc_out` / `bnc_in` / `led` / `button` / `status`;
   - for fixed uses, the TTL mode and its settings (e.g. BNC 1 =
     `pseudorandom`); for an open connector (BNC 2 OPTION), the output uses
     allowed and a default;
   - its polarity.
2. **Module config:** `ttl.enclosure` (`null` = bare Pi, today's behaviour).
   On load, the module applies the profile:
   - hardwired pins get their mode and label (user settings like the sync
     `system` stays editable); an open connector gets its label and
     default only, its use stays the user's;
   - LED connectors become `ttl.led_strips` entries on PIO with the right
     `/dev/ledsN`. Count and RGB/RGBW stay editable, and the boot config is
     written as now (`led_strip.sync_boot_config`).
3. **TTL card:**
   - **Connectors section:** connectors shown by name; a fixed connector's
     use is read-only, BNC 2 OPTION's is a Use dropdown limited to outputs;
     settings editable.
   - **Pins list:** free pins listed by terminal position and GPIO number.
   - **LED strips tab:** strips tied to their connector ("LED 1"), with the
     data-pin choice removed.
4. **Per-pin polarity:** `ttl.active_logic` is module-wide today. Hardwired
   buffered outputs are active-high. Add `ttl.pins.<gpio>.active_logic`
   (falling back to the module setting), so terminal-block kit that needs
   active-low doesn't flip the BNCs. Touches `ttl_module.py` pin setup, the
   protocol runner's level mapping and `hold_pin` / Test line.
5. **saviour-config:** the TTL role step asks "Which enclosure?" (bare Pi,
   v1, …) and writes `ttl.enclosure`. For an enclosure, the LED-strip
   questions are replaced by "LED count and type for each LED connector in
   use".
6. **Protocol designer / Hardware modal:** TTL lines and strips show their
   connector names.
7. **Rig check:** a rig profile can expect "a TTL module with enclosure v1",
   and Quick setup's sync-lines step points at "BNC 1".

## Open questions

- PoE HAT model for the enclosure, and which GPIO it takes (fan, ID pins).
- Isolated BNC IN / STIM, or plain buffered? It depends on what's at the
  other end (Open Ephys acquisition board, shocker, pyControl).
- Three or four LED outputs? Is a shared LED power input enough, or should
  each output have its own fuse?
- Should the status LED follow REC, or show its own states (armed / recording
  / fault)? Own states would need a new pin mode.
- Does anything on the TTL module need I2S (GPIO 18-21) later? If so, take
  18/20/21 off the terminals. 19 is already BNC 2 OPTION.

## Validation (accept tests)

- Bench, per buffered output:
  - scope the edge at the BNC: 5 V level, rise time, and no ringing on 2 m
    of coax;
  - Open Ephys sees BNC 1 sync and BNC 2 OPTION in each of its uses
    ("Seen in Open Ephys"
    confirmation);
  - BNC IN timestamps a function-generator edge within the input path's
    known latency.
- LED outputs through the 74AHCT125: solid colours correct on an RGBW strip
  (no shifting pattern), all four connectors at once, LED supply under full
  white without browning out the Pi.
- Short-circuit test on a terminal (the series resistor holds), and a 5 V
  applied to a terminal pin (no damage).
- Software: enclosure `v1` applied on a fresh module from saviour-config, TTL
  card shows connectors, hardwired uses can't be changed, a protocol on
  BNC 4 STIM + LED 1 runs in a session.
