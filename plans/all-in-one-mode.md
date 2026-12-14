# All-in-one mode: controller and camera(s) on one Pi

- **Status:** proposed (after dual camera; not v0.12)
- **Created:** 2026-12-10
- **Owner:** ascottg
- **CLAUDE.md ref:** "Open work → Reliability / UX": all-in-one mode.

## Why

Some recordings don't justify a rig: a pilot in a room with no PoE switch, a
one-off filming, a lab trying SAVIOUR with one Pi and a camera, or
development away from the desk fleet. Today that needs a controller Pi, a
module Pi and a switch.

The first idea was a **standalone camera module** with its own minimal web
GUI and Wi-Fi access point. Rejected (2026-12-10):

- A second UI that slowly re-implements camera settings, recording, preview
  and file handling, and drifts from the controller frontend.
- Dual camera runs one process per camera, each its own module
  (`plans/dual-camera-module.md`); a per-module GUI would have to rejoin them,
  which is the controller's job.
- The module leans on the controller for more than the UI: PTP grandmaster
  (the start gate refuses without it), the export share, health and alerts.

Instead, **one Pi runs the controller role and its camera module(s) at
once**, talking over loopback. The full UI, sessions, compose, NWB, the REST
API and rig checks work unchanged; the work is in plumbing.

## Design

### Roles on one device
`/etc/saviour/config` holds one `ROLE`. Add `ROLE=all_in_one` with the
module `TYPE` (`camera`, `dual_camera`, later `hailo_camera`).
`saviour-config` installs both roles' services: the controller's
`saviour.service` plus one module unit per camera (dual camera already needs
more than one module process per Pi, so templated units are shared work).
`saviour-status` shows both.

### Addresses
- Controller services bind `interface.listen_on` (default: eth0's address).
  All-in-one binds loopback, plus the access point's address when it's on
  (a list, not one value: `resolve_listen_host` returns a single host today).
- Modules find the controller by Zeroconf; in all-in-one they're told
  `127.0.0.1` directly (no mDNS needed, works with no network at all).
- eth0 may be absent or used as a normal client (a lab network for the
  NAS), so nothing may assume `10.0.0.1` or that the Pi is the DHCP server.

### Clock
- One clock: module and controller read the same system clock, so PTP
  between them means nothing. The module's PTP start gate
  (`recording.ptp_start_gate_us`) and mid-recording PTP warnings are skipped
  when the controller is local; the session records `clock: local` so
  analysis knows timestamps aren't PTP-disciplined.
- Wall time with no network: the Pi 5 RTC (battery fitted) keeps it across
  reboots. Without NTP, offer "set clock from browser" on the web UI when the
  clock is clearly wrong (before the image build date), using the
  `timedatectl` NTP-off/set/on dance from `docs/HARDWARE_NOTES.md`.
- Two cameras on one Pi already share one clock; framesync between them is
  unchanged.

### Storage and export
- The share lives on the same disk, so export becomes a local move (same
  directory layout, same `_recording.json` and hashes,
  `plans/recording-file-hashing.md`), not a CIFS copy.
- Getting data off: the existing session download in the UI, a USB drive
  (copy session to the first mounted removable disk, with a progress bar), or
  the NAS export when eth0 is on a lab network.

### CPU
Software H.264 is already the largest cost and two encoders roughly double
it. The controller is light when idle, but post-processing (compose, NWB,
ephys) and Samba would compete. While anything records: refuse new
post-processing jobs (queue them), don't run the Samba share (not needed
locally), keep the frontend static. Measure with the dual camera bench plus
the controller running.

### Wi-Fi access point (optional)
NetworkManager on Bookworm can host one (`nmcli` hotspot). It turns the AP
into the trust boundary, so under the threat model:

- WPA2/3 only, with a **unique passphrase per device**, generated at setup
  and shown once (and on `saviour-status`); never a shared default.
- The admin password must not be the default `saviour` while the AP is on.
- The wlan0 default-deny firewall gets an exception for this mode only:
  web UI, MJPEG preview, DHCP/DNS on the AP interface; nothing else.
- The unauthenticated MJPEG stream and plain-HTTP password become reachable
  by anyone in range with the passphrase: same caveat as the LAN, stated in
  `docs/readthedocs/security.md`.
- Can't be AP and Wi-Fi client at once on the built-in radio.
- Check animal-facility rules: some procedure rooms don't allow Wi-Fi
  devices. AP off by default; eth0 with a laptop works too.

## Phases

0. **Decide** after dual camera step 4, with real CPU numbers.
1. `ROLE=all_in_one`, loopback addressing, both roles' services, PTP gate
   skipped with `clock: local`; a session records and exports locally.
2. Data off the Pi: USB copy; NAS export over eth0.
3. Clock from browser; post-processing held while recording.
4. Access point with per-device passphrase and firewall exception.
5. `dual_camera` and `hailo_camera` in all-in-one.

## Accept

- From power-on with no network cable, a laptop on the AP (or eth0) opens the
  UI, starts a session, records both cameras for 30 min, stops, and copies
  the session to USB; `_recording.json`, CSVs and hashes match a rig session.
- No frame drops beyond the same camera's rate on a rig at the same settings.
- With the AP on, only the listed ports answer on wlan0 (`nmap` from a
  client), and the passphrase differs between two devices set up from one
  image.

## Open questions

- Does the frontend need an all-in-one layout (no module list, one rig), or
  is the basic variant fine with one or two modules?
- Can an all-in-one Pi later join a rig as a plain module without
  re-imaging (role change back)?
- Habitat-style fleets: never; this is for one or two cameras.
