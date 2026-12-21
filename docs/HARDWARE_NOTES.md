# Hardware notes

Full hardware findings, moved verbatim from `CLAUDE.md` on 2026-10-06
(`CLAUDE.md` keeps the condensed rules).

## AudioMoth USB microphone

- **Device name encodes sample rate.** The AudioMoth firmware names its USB audio device after its current sample rate (e.g. `250kHz AudioMoth USB Microphone`). Calling `configure_audiomoth()` to change the rate causes PulseAudio/PipeWire to drop the old device ID and register a new one. Any code that stores a PulseAudio device ID (e.g. `self.audiomoths`) must re-discover after reconfiguration — otherwise `soundcard.get_microphone(id)` raises `IndexError` intermittently while the monitoring stream (opened at startup) keeps working on the stale stream.
- **Effective bandwidth is much lower than Nyquist at low sample rates.** The EFM32's PDM decimation filter provides only a fraction of the theoretical bandwidth: ~5 kHz usable at 48 kHz, ~20 kHz at 96 kHz, ~70 kHz+ at 192 kHz. 192 kHz is the only rate suitable for ultrasonic rodent vocalisation work. Do not assume Nyquist = usable bandwidth.
- **External microphone input** (hardware ≥ AudioMoth 1.2.1 / USB Microphone 1.0.0, firmware ≥ 1.3.2): `AudioMoth-USB-Microphone microphone` lists each unit's inputs, `(…)` round the active one (`int (ext)` = external available and in use). It takes no serial on the query form (`microphone <serial>` → "Could not parse arguments"); `microphone int|ext <serial>` switches. Found 2026-11-11 with an EM258: the firmware switches to the external mic by itself when one is plugged in, and switching either way does **not** re-enumerate the USB device (same PipeWire device, nothing in `dmesg`). Buzz-to-audio timing on the EM258 matched the internal mic within ~0.2 ms (`docs/AV_SYNC_TEST.md` → External microphones), so one sync calibration serves both inputs. **A switch sent soon after an `update`/`config`, with a `microphone` query in between, is silently dropped** (firmware 1.3.2: "Sent MICROPHONE command", but the unit stays put and the *next* switch lands it one behind); a switch takes ~0.7 s to show in the query. The module waits 1 s after an update before any `microphone` command and confirms each switch by polling, resending once.
- **Monitoring and recording use separate soundcard recorders** on the same physical device. PipeWire supports multiple simultaneous readers, so this is intentional and works correctly.

### Flashing AudioMoth firmware from the Pi (2026-12-15)

`tools/audiomoth_flash.py` (`list`, `download`, `flash --all|--device`)
does the AudioMoth Flash App's non-destructive flash from the module Pi:
HID message 0x0A puts a unit on USB Microphone or standard firmware into its
serial bootloader (`2544:0003`, "EFM32 USB CDC serial port device"), XMODEM-CRC
upload, bootloader `c` CRC checked against the release's Flash CRC
(CRC-16/XMODEM of the 240 KB area, 0xFF-padded: 1.3.4 = `1CB3`). First run on
the rack Pi (`microphone_8803`): three units 1.3.2 → 1.3.4, bootloader 1.02,
421 blocks each, CRC matched. Two things seen:

- **The bootloader greets the port as it opens** and the tty echoes that
  back before pyserial turns echo off, so the unit answers `?` to each echoed
  character for a moment; the tool waits for the line to go quiet first.
- **After the reset the unit stayed off USB** (disconnect, no re-enumeration)
  until the Pi was rebooted, which power-cycles the USB ports. A missing unit
  after a matched CRC is not a failed flash.

USB Microphone firmware shows as the configuration device `10c4:0002`
("AudioMoth") while the unit's switch is at **USB/OFF**, and as a microphone
(`16d0:06f3`) at **DEFAULT** or **CUSTOM**; the module only sees the latter.
`/dev/hidraw*` is root-only unless `saviour-config`'s udev rules (2026-12-15)
are in place.

### USB bandwidth: AudioMoths per Pi 5 USB 2 bus (2026-12-16)

A Pi 5 has two USB 2 buses (`usb 1-*`, `usb 3-*`), two ports each. An
AudioMoth is a full-speed device; at **384 kHz** the first unit on a bus
takes the bandwidth and the second gets `Not enough bandwidth for
altsetting 1` in the kernel log and streams nothing (rack Pi, 4 units: the
live monitor drew 2 of 4, one per bus). Units keep the last rate they were
set to, and the module used to open the monitor at that rate until the first
recording reconfigured them; it now sets `audiomoth.sample_rate` at start-up
when any unit differs. **Four units per Pi means 192 kHz or below**;
384 kHz allows one per bus (two per Pi). Not yet confirmed: four at 192 kHz
streaming together for an hour.

### 19-inch microphone rack unit (2026-12-15)

Four microphone module Pis in one 1U rack unit, 16 front-panel 3.5 mm line
inputs (4 AudioMoths per Pi, external input), a red recording LED per Pi.
Per Pi, BCM numbering:

| Part | GPIO | Header pin | Ground | Config |
|---|---|---|---|---|
| Piezo for the sync self-test | GPIO17 | 11 | 9 | `sync_pulse`: `buzzer_pin: 17`, `drive: "pwm"`, `tone_hz: 4000` (audible; chosen for the rack boxes 2026-12-16, 5/5 on all four AudioMoths, sd ≤1.2 ms; re-checked 2026-12-21 without calibrating: 10/10 on all four, SNR 35-38 dB, sd 0.37-0.75 ms, medians within 1 ms of the stored offsets; then recalibrated: A -4.42, B -4.60, C -4.85, D -4.50 ms, run-to-run ~0.5 ms), `led_pin: null`; the module writes `dtoverlay=pwm-pio,gpio=17` into `/boot/firmware/config.txt` itself (reboot from the Sync tab) |
| Red recording LED (330 ohm) | GPIO21 | 40 | 39 | `module.status_led_pin: 21` (confirmed working on a microphone module 2026-12-21) |

One piezo calibrates all four AudioMoths on its Pi (the self-test switches
each to its internal mic), so mount it close to and roughly equidistant
from the four boards, or set `mic_distance_m`. **The 3.5 mm extension
from each AudioMoth to the panel counts as a plugged-in mic**: the firmware
switches to its external input whether or not a mic is at the panel, so an
empty panel socket records an open cable (hum and noise, no room sound;
2026-12-16, transients appeared once a mic was plugged in at the front).
Set an unused channel to the internal input, or ignore its files. The sync
self-test still switches each unit to its internal mic. GPIO21 is I2S data out: fine
on a microphone Pi, not on a sound module with a DAC HAT. Not yet checked:
4 AudioMoths on a 1 GB Pi 5 for an hour (memory, dropped blocks).

## Controller clock (PTP grandmaster)

- The controller runs `phc2sys` to discipline the system clock from its PTP hardware clock. This means `systemd-timesyncd` / NTP is active and `timedatectl set-time` will fail with *"Automatic time synchronization is enabled"*. Any code that sets the system time must disable NTP first (`timedatectl set-ntp false`), set the time, then re-enable it (`timedatectl set-ntp true`) — ideally in a try/finally.

## Hailo AI HAT / PCIe driver (`apa_camera`, `hailo_camera`)

- **`hailort-pcie-driver` needs `dkms` installed *before* it does, or it silently falls back to an unmanaged one-off kernel module build that breaks again on the next kernel upgrade** (found 2026-08-18). If `dkms` isn't present, the postinst prints `Failed to install PCIe driver to the DKMS tree. Trying to install PCIe driver without DKMS` and builds a plain module for the *currently running* kernel only — nothing rebuilds it on the next `apt upgrade`, so `modprobe hailo_pci` then fails with `Module hailo_pci not found`. Fixed for new installs by ordering `dkms` ahead of `hailo-all` in both variants' `variant.conf` `APT_PACKAGES` (the loop installs one at a time in list order). Already-provisioned Pi in this state: `sudo apt install dkms && sudo apt install --reinstall hailort-pcie-driver && sudo reboot`.
- **Diagnostic order for "Hailo device not found"**: `lspci | grep -i hailo` first (is the PCIe link up? if not, check `dtparam=pciex1`/`dtparam=pciex1_gen=3` in `/boot/firmware/config.txt`, reboot after adding) → `lsmod | grep hailo` → `dmesg | grep -i hailo` → `dkms status` (built against the running kernel per `uname -r`?).
- **Hailo-8 vs Hailo-8L**: `lspci | grep -i hailo` names the actual chip. `tools/convert_to_hailo.py`'s `--hw-arch` defaults to `hailo8l` but some devices carry the full Hailo-8 (26 TOPS vs 13). Note `lspci` sometimes says generic "Hailo-8" for a real 8L — confirm via `hailortcli fw-control identify` (`.arch`).

## Pi 5 PoE power delivery (NVMe controllers + PoE HAT modules)

Every device is a Pi 5 powered over PoE — controllers via the 52Pi EP-0240 M.2 NVMe M-Key PoE+ HAT, most modules via the Waveshare "PoE HAT (F)".

- **NVMe autonomous power-state transitions (APST) can wedge the whole device, requiring a manual power cycle** (found 2026-08-25, live on a habitat controller booting from a Kingston SKC3000S512G). Diagnosed from `journalctl -b -1 -k`: bursts of `nvme nvme0: I/O tag ... timeout, aborting req_op:WRITE`; the first two recovered, the third did not — journal goes silent for ~5 h until a manual power cycle (root filesystem hung). Not undervoltage (`vcgencmd get_throttled` was `0x0` the whole boot). Cause: the kernel default `nvme_core.default_ps_max_latency_us` (100 ms) lets the drive drop into a deep power-saving state it can fail to wake from.
  - **Fix**: append `nvme_core.default_ps_max_latency_us=0` to `/boot/firmware/cmdline.txt` and reboot. Applied automatically by `setup.sh`'s `configure_nvme_power_management()` (fresh) and `mend.sh` step 7/9 (deployed), both idempotent, both printing a reboot reminder. NVMe-specific, so controllers only. `multiclone.sh` clones inherit it (it only patches the PARTUUID) as long as the master image has had `setup.sh`/`mend.sh` run since this landed.
- **`PSU_MAX_CURRENT` (bootloader EEPROM) was found completely unset on the same controller** — the Pi 5 bootloader learns a high-amp supply via USB-C PD, which never happens over a GPIO-header PoE HAT, so it defaults to a conservative 3A budget instead of the ~4.5A both HATs can deliver. Both vendors document `PSU_MAX_CURRENT=5000` as a required step. Plausibly a contributing factor to the hang above.
  - **Fix**: `sudo rpi-eeprom-config --apply <config-with-PSU_MAX_CURRENT=5000>`, reboot. Applied automatically **fleet-wide** (not NVMe-gated) by `setup.sh`'s `configure_psu_max_current()` and `mend.sh` step 8/9, both idempotent.
  - **Caveat**: `rpi-eeprom-config --apply <file>` defaults to bundling the *latest available* bootloader firmware release when the file doesn't pin a `.bin` — so applying just this one line can also silently bump the bootloader firmware (same stable channel). Harmless in practice.
  - Like the NVMe fix, `rpi-eeprom-config` reads the *currently running* config — it won't self-report `[OK]` until after the reboot.
- **Module-side reboots have now been seen too** (found 2026-08-27, habitat session `CRLLT3-247Cameras-camera-173650`) — 5 of 16 camera modules each did one unexplained full OS reboot over 19 h (`health.json` `uptime` reset, segment counter restarted). The 2 h journal retention was too short to catch the cause. A `Waveshare PoE HAT (F)` module browning out under sustained encode + hourly concurrent-export load is exactly the `PSU_MAX_CURRENT`-unset scenario — rule it in/out first on the affected Pis (`camera_34ec`, `camera_a2d2`, `camera_d549`, `camera_d586`, `camera_98b7`).
- **Each recording session now exports its own journal snapshot** (2026-08-27, `fix/habitat-session-followups`) — `Recording.stop_recording()` writes `<session>_<module>_journal_(<ts>).txt` (saviour.service + kernel, `--since` the recording start) into `to_export/`, so it rides the normal export to the share next to the footage. Best-effort; toggle with `recording.export_session_journal` (default on).
- **Export Diagnostics bundle now includes previous-boot + kernel journals** (2026-08-27) — was `journalctl -u saviour.service -n 500` per side (current boot, unit only, no kernel), structurally blind to a reboot cause. Now each module returns: `logs.txt` (current boot, 3000 lines), `logs_prevboot.txt` (`-b -1`), `kernel_prevboot.txt` (`-k -b -1`), `boots.txt` (`--list-boots`); the controller adds `kernel.txt`. Depends on persistent journald actually being on.
- **✅ Persistent journald never worked on any Pi — root cause found 2026-09-30 (branch `fix/journal-persistence-and-ptp-flood`).** Raspberry Pi OS ships `/usr/lib/systemd/journald.conf.d/40-rpi-volatile-storage.conf` (`Storage=volatile`); drop-ins override `/etc/systemd/journald.conf`, so the `Storage=persistent` that `setup.sh`/`mend.sh` wrote there was always ignored and every journal was RAM-only (the earlier "cloned from an old master image" diagnosis was wrong — `mend.sh` could not have fixed it). Both now write `/etc/systemd/journald.conf.d/99-saviour.conf` (sorts after `40-rpi-*`) + restart + `journalctl --flush`; `mend.sh` checks the *effective* `Storage=` via `systemd-analyze cat-config`. Verified on the desk module: a reboot now leaves the previous boot readable (`journalctl --list-boots` shows 2). Side effect: boots no longer start with the clock at "Aug 31". Roll out with `run_mend` fleet-wide **before** the next habitat reboot investigation.
- **`mend.sh` reboot marker: `/run/reboot-required`** — written (with a one-line `saviour mend: ...` reason) whenever step 7 (NVMe APST) or step 8 (`PSU_MAX_CURRENT`) *actually changed* something, and `mend.sh` exits `10` instead of `0`. Deliberately the same path Debian's `update-notifier` uses; `/run` is tmpfs so it self-clears on the reboot. `mend.sh --reboot` (opt-in, default off) reboots at the end iff the marker was written; `run_mend(reboot=True)` passes that through and its reply is `{"result": "reboot_required"}` (still a success). Find mended-but-not-rebooted devices: `[ -f /run/reboot-required ]` across the fleet, or exit-10 in `/var/log/saviour-mend.log`.
- **Diagnostic checklist for "Pi went unreachable, needed a power cycle"** on any Pi 5 in this fleet: `journalctl --list-boots` (find the gap and the preceding boot) → `journalctl -b -1 -k -g nvme` (timeout bursts; NVMe only) → `vcgencmd get_throttled` (flagged undervoltage — a live/sticky-since-boot read, not historical) → `sudo rpi-eeprom-config | grep PSU_MAX_CURRENT` (missing/wrong = firmware may have been power-budget-limiting; `[ -f /run/reboot-required ]` = fix queued but not activated) → NVMe devices also: `cat /sys/class/nvme/nvme0/power/control` (`auto` = APST active) and `/sys/module/nvme_core/parameters/default_ps_max_latency_us` (100000 = default/unmitigated).

## Sound HATs (`sound` module): DAC8x vs DAC Pro

Checked 2026-11-24 from the overlays shipped with Raspberry Pi OS (Bookworm,
6.12) and HiFiBerry's docs; **not yet on a fitted HAT**.

- **HiFiBerry DAC8x** (Pi 5 only): 8 channels = 4 stereo outputs. Overlay
  `hifiberry-dac8x` binds a **dummy codec** (`snd-soc-dummy`): nothing is
  probed, so with the overlay loaded the ALSA card appears whether or not the
  board is fitted. Software can't confirm the board; a missing DAC8x looks
  present. HiFiBerry has Pi 5 users set `force_eeprom_read=0` and
  `dtoverlay=hifiberry-dac8x` by hand, so its HAT ID EEPROM isn't read and
  `/proc/device-tree/hat` stays empty.
- **Raspberry Pi DAC Pro**: 2 channels = 1 stereo output (RCA and headphone
  carry the same signal). Overlay `rpi-dacpro` probes a PCM5122 over I2C, so
  the card only registers when the board answers; ALSA card name
  "RPi DAC Pro". Has a HAT EEPROM (firmware auto-loads the overlay).
- The fleet's PoE HATs carry **no** ID EEPROM (no `/proc/device-tree/hat` on
  the controller), so an audio HAT's EEPROM is the only one on the ID bus.
- Output count comes from ALSA (`aplay -D hw:CARD=<id>,DEV=0
  --dump-hw-params` → `CHANNELS: [2 8]` / `CHANNELS: 2`), board table as a
  fallback (`sound_hardware.py`). Output *n* = channels 2n-1, 2n.
- Nothing in `setup.sh` / `saviour-config` writes an audio overlay yet: it
  is set by hand in `/boot/firmware/config.txt`.

### Sound output timing (DAC8x, desk rig 2026-12-11)

- **Pi 5 pipes take data in bursts.** With 16 KB pages the pipe into
  `aplay` is one buffer that only accepts data once empty, so 5 ms block
  writes return four at a time and then wait ~20 ms. Timing blocks from each
  write's return made sounds up to ~20 ms late in a sawtooth (the card runs
  62.5 ppm off the PTP clock, walking cues through the cycle). Fixed by a
  fitted play clock in `SoundStream`.
- **Measured onset** (21 kHz 50 ms tone, two AudioMoths at 1 m, travel
  2.9 ms removed, TTL pulse at the scheduled time as reference): a constant
  +5.6 ms after the fix, p5-p95 spread 0.9 ms, no drift over 30 min (890
  cues). With `sound.output_latency_offset_ms = 5.6` on `sound_96d1`:
  -0.14 ms median (A1), +0.33 ms (A2), p5-p95 within ±0.5 ms (150 cues).
  The offset is per output chain (card + amp + speaker); re-measure for each
  rig with a mic at a known distance.

## Addressable LED strips ("NeoPixels") on a Pi 5 (`ttl` module)

Bench test 2026-12-05 on a bare Pi 5 (not a SAVIOUR module), strip powered
from the Pi's 5 V pin, data on GPIO4, short leads, no level shifter.

- **The strip we have is RGBW (SK6812-style), not WS2812B.** It reads
  32 bits per LED (G, R, B, W on the wire). Driven with 24 bits per LED,
  each LED takes in part of the next one's data. **The signature:** "fill
  white" looks right (every byte the same, so misalignment is invisible),
  but solid red/green/blue shows a multicolour pattern that shifts one LED
  per colour change; pixel 1 alone red is red, pixel 2 alone red shows
  **green**. A wrong colour *order* (RGB vs GRB) gives a *uniform* wrong
  colour instead.
- **The kernel's `ws2812-pio` overlay works** and is what the TTL module
  now uses by default (`driver: "pio"`). It runs on the RP1's PIO block,
  so timing is in hardware; no SPI; any GPIO 0-27; up to 4 strips (one PIO
  state machine each); RGBW with `rgbw=on`. Line:
  `dtoverlay=ws2812-pio,gpio=4,num_leds=60,brightness=255,rgbw=on`
  (`sudo dtoverlay ws2812-pio ...` loads it without a reboot). It makes
  `/dev/leds0` (root-only; `saviour.service` runs as root).
- **Writing:** 4 bytes per LED, R, G, B, W, the whole strip in one write;
  the driver reorders for the wire, shapes the bits and latches. A single
  byte at offset 0 sets brightness instead.
- **Brightness:** below 255 scales every channel (with gamma, per the bench
  notes), i.e. dimming by the LEDs' own PWM, and the values logged would not
  be the values emitted. The TTL module's suggested line uses
  `brightness=255`; dimming goes through the protocol's `brightness`, which
  is logged. (The bench notes also call `brightness=0` a pass-through; not
  confirmed, and it may mean "off".)
- **3.3 V data with no level shifter worked** on short leads. Treat that as
  marginal (SK6812 wants ~0.7 × VDD ≈ 3.5 V); keep the 74AHCT125, ~330 Ω
  series and 1000 µF at the strip on the rig, plus a separate 5 V supply
  for more than a handful of LEDs.
- **Not yet measured:** how long a write to `/dev/leds0` blocks and when the
  LEDs latch relative to its return (SPI is ~2 ms for 60 LEDs); what the
  driver does when a frame is shorter or longer than `num_leds`; behaviour
  through a level shifter; the real LED count.

- **`/dev/ledsN` does not follow the order of the overlay lines** (rig
  `ttl_2904`, 2026-12-07): with `gpio=4` written first and `gpio=17`
  second, the kernel logged `GPIO 17 as /dev/leds0` and `GPIO 4 as
  /dev/leds1`. Nodes are numbered in probe order, which followed the device
  tree (later overlays' nodes first). The module now takes each strip's node
  from the kernel's `Instantiated N LEDs on GPIO g as /dev/x` line.
- **The driver drops frames silently:** `write()` copies the frame and returns;
  a work item sends it, and if `pio_sm_xfer_data` fails the frame is skipped
  with no error (`drivers/misc/ws2812-pio-rp1.c`). So "off" in software isn't
  proof; Off blanks every strip twice, and writes to different strips are
  spaced 4 ms apart.

## Module offline detection

- Modules do **not** send a graceful mDNS goodbye on ungraceful disconnection (power loss, switch unplug). The heartbeat timeout (90 s, `HEARTBEAT_TIMEOUT_SECS` in `modules.py`) is the only mechanism for these. `last_heartbeat_time` must be non-zero before the timeout fires, so newly registered modules with no heartbeat yet are not immediately evicted.

## PTP network topology (multi-switch habitats)

The controller is the PTP grandmaster; every module disciplines its PHC from it. The fleet switches (habitat rigs: **TP-Link TL-SG1218MPE**, 16-port Gigabit PoE+ "Easy Smart") are **plain L2 — not IEEE 1588 transparent or boundary clocks**. That has two consequences `ptp4l` cannot correct for:

- **Every switch hop adds variable queuing (residence) delay** to PTP event messages. A non-PTP switch doesn't measure or subtract it, so it shows up as offset jitter that grows with hop count.
- **Bulk traffic on a shared link delays PTP packets** — a Samba export frame in flight makes the next Sync/Delay_Req wait behind it. `ExportQueue` caps this at `max_concurrent_exports`, but even 1–2 concurrent ~250 MB transfers across the trunk a module syncs over is enough to nudge a marginal slave over threshold.

**This is fixed by wiring, not code.** SAVIOUR must stay topology-agnostic — do not add QoS-tuning, VLAN-aware logic, or per-habitat network assumptions. The standard for any habitat, independent of module count:

1. **Grandmaster (controller) and the export share on the same switch.** That switch is the PTP root.
2. **No module more than 2 switch hops from the controller** (1 is ideal).
3. **No third switch in the PTP path.** With two habitat switches, link them *directly* — SFP-to-SFP — not via an aggregation switch.
4. If a building uplink is needed, hang it off **one** habitat switch as an edge port so grandmaster traffic never traverses it.
5. Beyond 2 switches per habitat, or if contention persists at 2 hops, the answer is **PTP transparent-clock switches**, not config.

**Found 2026-08-27** (habitat session `CRLLT3-247Cameras-camera-173650`): two TL-SG1218MPEs joined *via a third switch* gave far-side modules a 3-hop uncorrected path vs 1 hop for modules on the controller's switch, matching the clean-vs-marginal split (8 stable / 12 unstable, the 12 including all 4 microphones). Remedy: direct SFP link between the two switches, controller + share on one, middle switch demoted to edge-uplink-only. Confirm before/after by mapping module MAC → switch port (each switch's web GUI, Monitoring → MAC address table) against the controller's `ip neigh`, and a fresh `/api/ptp_history.csv` a day after. This was a *secondary* contributor — the primary cause of the hourly sync episodes was the `_check_ptp_health()` restart loop, whose fix is **now merged** (`9d42893f`, `b0191ba1`); re-measure on a 24 h habitat run (roadmap A8) before deciding how much the rewire still buys.

## Camera framesync (multi-camera timing)

The camera module supports `camera.sync_mode: "server" | "client" | "none"` — **libcamera's software sync**, not GPIO. The server broadcasts timing packets over UDP; clients adjust their framerate to match.

> **Open decision (2026-09-07): default `sync_mode` to `none` (free-run)?** The sync *client*'s continuous frame-interval nudging is what makes its encoder drop handed frames (server stays clean) — the cause of the `_StreamCursor` misindexing / client-lags-in-compose problem. Behaviour scoring / ethograms don't need sub-frame cross-camera identity (`video_compose` grid-resamples by `timestamp_ns` to ±½ frame). Recommendation + blocking checks: `plans/multicam-frame-alignment-and-sync-provenance.md` → "Decision to make". Also: the `sync_enable`/`SyncFrames` note below is **stale** — current `camera_base._start_new_recording` deliberately does *not* arm them (joins existing phase state).
> **Decided 2026-10-02: keep framesync on by default** (owner's call), with the systemd watchdog as the backstop for its worst failure. Found live that day: with libcamera 0.5.2, a sync **client** whose server disappears blocks in `RPiController::Sync::process` → `recvfrom()` on the IPA thread, so its capture stops; any `Camera.stop()` then waits on that thread forever, and picamera2 calls it holding the GIL, freezing the whole module process (no heartbeats, logs or commands). The controller's FrameSync reconcile triggers exactly that stop when the server drops out. `WatchdogSec=60` (`src/shared/sd_watchdog.py`) now restarts such a process in ~1 min (thread stacks to the journal via faulthandler); in a session the controller re-arms the module and records the gap. Residual: a server dropping out mid-session costs every client ~1-2 min of video, not just the server. Upstream fix would be a non-blocking/timeout recv in libcamera's rpi.sync.


- **`SyncTimer` metadata**: counts down (µs) to the agreed sync point, then goes negative. A very negative value (e.g. −26 s) means sync was established long before recording started — not an error.
- **`SyncReady` metadata**: True on the single frame where sync fires. The encoder's `sync_enable = True` discards frames until this fires. `SyncFrames` is set in `_pre_create_first_segment()` to force a fresh sync point close to T=0. The per-frame timestamp CSV is opened in `_start_new_recording()` (not `_pre_create_first_segment()`) so CSV row 0 always corresponds to video frame 0.
- **Phase offset**: even after sync-lock, there's a fixed per-session inter-camera phase offset (typically 0–8333 µs at 120 fps). A hardware characteristic of when the client's frame clock happened to be when sync was established — **not** a PTP error. Constant within a session; calibrate out from the `framesync_per_frame.csv` sidecar.
- **120 fps limitation**: libcamera sync requires the target framerate to be significantly below the camera's max so the client can speed up to catch the server. At 120 fps on Pi Camera Module 3 the client has no headroom and cannot phase-lock. `sync_enable`/`SyncFrames` is still used best-effort with a 2 s fallback timeout.
- **PTP two-servo rule**: `ptp4l` disciplines the PHC; `phc2sys` disciplines `CLOCK_REALTIME`. The recording-**start** gate (`_check_ptp_sync` in `recording.py`, every start path) checks both `ptp4l_offset` and `phc2sys_offset` against **`recording.ptp_start_gate_us`** (default **50 µs**, its own key since 2026-08-28 — split off `ptp_threshold_us`, now only the looser mid-recording "degraded" *warning*, ~1 ms). Both keys are on Settings → Thresholds. `phc2sys_freq` (ppb) reflects the crystal's natural offset and is typically 20,000–30,000 ppb on settled hardware — **normal, don't gate on it**. What matters is the *difference* between cameras' freq values. Wait 5–10 min after a camera reboot before recording for phc2sys to converge.
- **Framesync analysis**: `tools/analyse_framesync.py` reads per-session timestamp CSVs and reports inter-camera offset stats including clock drift (µs/sec) and detrended jitter. Run with `source env2/bin/activate` (needs pandas). The "mean offset" includes the fixed phase offset; the **detrended p95** is the meaningful accuracy figure (<20 µs with settling PTP, <5 µs when fully converged).
- **On-Pi CPU/NPU load costs the sync *client* frames** (measured 2026-09-08, `tools/framesync_sweep.py`). Anything sharing the Pi with the H264 encoder — most notably `hailo_camera` preview inference — can make the encoder drop handed frames (CSV row written, no container frame) and jitter the capture cadence. It only bites the sync **client** (the server stayed 0-drop at every setting) and only past a load threshold: at 30 fps, `hailo.infer_every_n=1` (inference every frame) → ~6 capture drops + 1 encoder drop + gap-CV 0.056 per 60 s; `infer_every_n≥2` is indistinguishable from inference off. PTP offset is unaffected (~38 µs throughout) — this is throughput, not timing. Re-check `framesync_report.json` / `analyse_framesync.py` after any change to a camera's fps, sensor mode, `sync_mode`, or (hailo) `model` / `infer_every_n`. `tools/framesync_sweep.py` automates a config sweep via the REST API + SSH. See `plans/multicam-frame-alignment-and-sync-provenance.md` item 3.

## Two cameras on one Pi 5 (`dual_camera`, bench 2026-12-10)

`tools/dual_camera_bench.py` on a Pi 5 (fan) with two IMX708 Wide NoIR,
both recording at once, software H.264 at 5 Mbit/s each:

| Per camera | Result | Mean CPU | Max temp |
|---|---|---|---|
| 1536x864 @30 / @60 | clean | 32% / 64% | 61 / 68 °C |
| 1920x1080 @30 | clean | 40% | 64 °C |
| 2304x1296 @30 | clean (2 h: 99.95%, see below) | 63% | 76 °C |
| 2304x1296 @40 / @50 | ~32 fps delivered either way | 77% | 74 °C |
| one camera alone, 2304x1296 @50 | clean | 43% | 65 °C |

- Encoder drops were zero throughout: the `.ts` always held every frame in
  the CSV, so overload shows as capture gaps, never as silently missing
  frames. Whether the ~32 fps ceiling at full view is CPU or the shared ISP
  wasn't separated.
- **SD writes stall capture.** A 1 GB write to the SD card mid-recording
  froze both cameras for ~5.6 s at once (frames dropped on both). With 16
  buffers a camera has ~0.5 s of slack at 30 fps. On the 2 h run two
  simultaneous stalls (0.7 s, 1.1 s) with nothing in the journal were most
  likely the card (from a known-bad batch). Keep other writes off a
  recording camera's card.
- Camera 0's ribbon came loose once (`Camera frontend has timed out!` on
  that camera only, `rpicam-vid` too); re-seating fixed it.
- Framesync on one Pi (rig, 2026-12-11, 1920x1080@30, 10 min): server and
  client on the same Pi hold -37 us (p5-p95 -69..+36 us, drift -0.4 us/min);
  both cameras as clients of a server on another Pi hold -192 us and agree
  with each other to a few us. Earlier "same-Pi drift" (+85, -488 us/min)
  was a server that sent nothing: **libcamera keeps the sync socket of a
  camera's first role**, so a client re-elected as server in place logs
  "Send packet" but no packet leaves (seen with `RPiSync:DEBUG`, on 0.7.1 and
  0.8.0). Camera processes now restart on a role change.
- **SAVIOUR at the cap (rig, 2026-12-11):** both cameras 2304x1296@30 with
  sync on hold 30.0 fps, 0 dropped, CPU ~64 % (as the bench), callbacks
  ~1.5 ms a frame, camera thread ~50 % of a core each. Before that, camera 0
  ran at 25 fps because `camera.monochrome` converted every frame in Python
  (~8 ms a frame); it is now ISP `Saturation` 0. Anything per-frame on the
  full-size frame in Python costs a dual Pi its headroom: check the
  "Recording alive" line's callback time after adding one.
- **1920x1080 @40 in SAVIOUR (2026-12-14, 1 h, both cameras, sync on, on
  PoE):** 144,091 / 144,089 frames, 2 dropped on camera 0 and none on camera
  1, frame sync 95% within 69 us, CPU mean 63% (p95 68%), 54 C, no
  throttling. Lower CPU than 2304x1296 @30 (~75%) at nearly the same pixel
  rate.
- The desk dual camera Pi runs on PoE (all its results above are on PoE).
- Not yet tested: 1536x864 above 60 fps, Hailo on two cameras.

## Camera crop vs hflip / vflip (2026-12-09)

Tested on `hailo_camera_0fcc` (Camera Module 3, sensor mode 2, 1920x1080): a
saved crop (`camera.crop_rect`, normalised to the mode's `crop_limits`) lands
where it was drawn on the **flipped** preview. Left-half crop + `hflip`
showed the scene's right side, mirrored, i.e. the left half of what the
flipped preview shows; top-half crop + `vflip` likewise showed the bottom
of the scene flipped to the top. So libcamera applies `ScalerCrop` in the
output's (post-Transform) orientation, and `crop_geometry` needs no
remapping for flips or for 180° rotation (done in the ISP as hflip+vflip).
90°/270° software rotation was not tested.

