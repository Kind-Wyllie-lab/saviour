# Dual-camera module: two cameras on one Pi 5

Status (2026-12-10): **step 0.1 (encode load) done, steps 1-2 and the step 4
basics built, not yet run on hardware.** Open: framesync with two clients on
one Pi (step 0.2 / step 3), Pi grouping on module cards, Hailo (step 5), PoE
power, the accept tests. Bench results: `docs/HARDWARE_NOTES.md` → "Two
cameras on one Pi 5"; what was built: `docs/CHANGELOG.md` 2026-12-10.

## Built (2026-12-10)

- Type `src/modules/variants/dual_camera/`; `Module.MULTI_INSTANCE` with the
  camera index from `SAVIOUR_CAMERA_INDEX` (`src/shared/service_unit.py`).
- IDs `dual_camera_<mac4>c0` / `c1` (not `_c0`: keeps the controller's
  type-from-ID and export's short ID unchanged).
- **systemd: not a template unit.** Camera 0 stays `saviour.service` (so every
  existing restart / journal / update path works), camera 1 is
  `saviour-cam1.service`, `PartOf=saviour.service`. Written by
  `saviour-config` from `CAMERA_INSTANCES=2` in `variant.conf`.
- Camera 1 has its own config dir, recording folder, export mount, MJPEG port
  (8081) and journal unit. Camera 0 alone restarts PTP and syncs SSH; an
  update takes a Pi-wide lock.
- Caps (step 2) from the bench: 2304x1296x30 px/s and 60 fps per camera, in
  `dual_camera_config.json`; clamped at configure time, refused on save with
  the reason shown on the card, over-limit presets greyed out.
- System → Network: a row per module on a shared IP. Mock has a dual Pi.

## Still to do

Done on the rig (2026-12-11): provisioned `dual_camera_2904`, both cameras
register, record, export and update from the controller; framesync with a
local server + client (-37 us over 10 min, after the libcamera role-switch
fix) and with both cameras as clients of another Pi (-192 us, agree to a few
us); System page groups the two under one Pi row (collapsible), Pi-wide vs
camera actions; over-cap frame rates clamped (not refused) from card, REST
and the view editor.

Open:
- Accept tests below: compose/NWB with a single-camera Pi still to do.
- 24 h run (2026-12-11/12, `dual_cap_24h-dual_camera-151658Z`, 2304x1296
  @30 both, sync on): 24 h, 46 GB, 48/48 hourly exports, PTP p95 0.6 us,
  99.6 % of frames matched (95 % within 98 us), no crash, no throttling
  (51-60 C). **Not zero drops**: 0.30 % overall, 0.15-0.2 % in a normal
  hour, 0.5-1.7 % in five hours where the Pi's CPU sat at ~93 % instead of
  ~75 % for exactly one segment (rollover to rollover): two while previews
  were watched, three at night with no UI client (20:17, 00:17, 03:17).
  Cause of the night hours unknown: the Pi's journal is RAM-only
  (`99-saviour.conf` missing, run `mend.sh`) and had rotated. Next long
  run: log per-process CPU every minute.
- Kill test (2026-12-14, `dual_kill_test-dual_camera-131706Z`): passed:
  camera 0 recorded straight through (no frame gap > 200 ms); camera 1
  back in 10 s, re-armed into the session once its PTP reported (47 s
  after the kill); gap recorded (`not_recording`, 67 s, recovered). It
  found a bug, fixed: the killed segment's timestamps CSV was empty (rows
  sat in a 1 MiB buffer until close), so ~100 s of video had no frame
  times. The gap record starts ~20 s before the kill (last heartbeat).
- Camera 1 shows a rare 100-270 ms capture stall (one per session, 3
  sessions); camera 0 none. Cause not found.
- Quick setup previews for a dual_camera Pi (cards, confirmations,
  rig profile count and `saviour-status` done 2026-12-11).
- 1536x864 above 60 fps untested (cap stays 60 until it is).

## Goal

The Pi 5 has two camera connectors. A new module type, `dual_camera`, runs a
camera on each, with the limits the Pi needs **built into the type**: a cap
on what each camera may be set to, settings that cost too much locked off,
and the framesync roles the Pi can actually hold. Main use is the plain
camera and later the Hailo camera; the APA and Loom cameras don't need it.

## Decisions so far

- **Its own module type**, not a flag on `camera`: a variant already is
  "`CameraBase` subclass + config file + `variant.conf`", so the type is
  cheap, and it gives the caps, the install steps and the rig-profile entry a
  home.
- **One process per camera** inside the type. Each process registers as its
  own module of type `dual_camera`, so sessions, framesync election, compose,
  NWB, rig checks, the REST API and the camera cards work unchanged. It also
  keeps a wedged camera from taking the other one down: with libcamera 0.5.2 a
  sync client whose server disappears blocks, and `Camera.stop()` then holds
  the GIL forever (`docs/HARDWARE_NOTES.md`), which in one shared process
  would freeze both cameras.
- **Plain camera first.** `dual_hailo_camera` is a second type, after the
  plain one works and NPU sharing has been tested (step 5).

## What the analysis found (2026-12-08)

### Framesync
- Same Pi doesn't mean hardware lock: each camera board has its own crystal
  and Camera Module 3 has no external trigger, so both cameras still need
  libcamera's software sync (`rpi.sync`). (GS / HQ boards can take a hardware
  trigger: separate project.)
- **Open: two sync clients on one Pi.** The server announces over UDP
  multicast; two clients on one host both listen on the same port. Whether
  that works depends on how `rpi.sync` opens its socket (`SO_REUSEADDR`).
  Unknown until tested. If it fails, a dual-camera Pi can only be local server
  + local client (or `none`), so a rig can have one dual-camera Pi at most and
  the election (`facade.py` `reconcile_framesync`) must know.
- Local server + local client on one Pi **works** (first rig session
  `dualcamerabench-104637Z`, 2026-12-11, `dual_camera_2904`, 1920x1080@30,
  70 s, election made c1 server and c0 client): c0's frames sit a median
  0.12 ms after c1's (p5-p95 0.08-0.16 ms), drifting ~0.06 ms over the run;
  an unsynced camera on another Pi wandered +/-15 ms. c0 0 drops, c1 one
  267 ms stall at 63.5 s (7 frames; CPU ~45%, no throttling, PTP within
  200 ns, nothing in the journals; the client kept running through it).
  Both exported to their own folders. Two *clients* on one Pi still untested.
- **But the client doesn't hold phase.** 15 min session
  `dualcamstall15m-105620Z` (same rig, c1 server, c0 client, 1920x1080@30):
  no stalls on any camera (~27,030 frames each, none lost), yet c0 slid
  steadily from +0.85 ms to +2.08 ms against c1, a straight line at ~0.08
  ms/min (1.4 us/s) with identical median frame periods and no correction
  (would be ~5 ms after an hour). `framesync_live` warned at +1062 us, then
  reported "recovered ... locked again" 30 s later although the slide just
  continued (it read the drift as a step). Open: whether the same drift
  shows between Pis (no multi-Pi sync session on the desk share to
  compare), whether libcamera's client corrects only at the sync point,
  and whether `framesync_live` should treat a steady slope as drift, not a
  re-lock.

### Frame timestamps
Better, not worse: both cameras' `SensorTimestamp`s come from one kernel
clock and one PTP-disciplined offset, so the two cameras on one Pi line up
with no PTP error between them. The per-frame CSV, `_encoder_active` gating
and `frame_clock` fits are per camera and need no change.

### CPU and other shared resources
- **No hardware H.264 encoder on the Pi 5**: picamera2's `H264Encoder` encodes
  in software (libav), already the largest per-camera cost; the 2026-09-08
  sweep showed the sync *client* dropping frames under extra load. Two
  encoders roughly double it, plus two sets of Python frame callbacks
  (overlay, CSV rows), two MJPEG previews and twice the hourly export.
- **ISP shared** between the cameras in turns: 2x 1080p30 probably fine, high
  resolution or fps on both maybe not. Camera buffer memory (CMA) may need
  raising for two sets of RGB888 buffers.
- **Hailo**: one NPU. The code already notes the 8L won't hold two VDevices
  at once, so two processes need the HailoRT multi-process service + its
  scheduler (or one process serving both). Inference rate per camera roughly
  halves (Lightning Pose ~29 fps on one camera → ~15 each).
- **Power**: the PoE-HAT reboots under encode load (`docs/HARDWARE_NOTES.md`)
  mean `PSU_MAX_CURRENT=5000` must be confirmed and a long stress run done.

## Step 0: bench test (about half a day, one Pi 5 + two cameras)

A standalone picamera2 script (`tools/dual_camera_bench.py`) that copies
`camera_base`'s configuration (RGB888 main + lores, software H.264 at the
config bitrate, timestamp overlay, per-frame CSV) for both cameras, each in
its own process.

1. **Encode load.** Both cameras at a grid of width x height x fps (720p30,
   720p60, 1080p30, 1080p50, 1296p30, ...), 30+ min each: CPU per core,
   encoder drops (CSV rows vs container frames), capture-interval jitter,
   SoC temperature, `vcgencmd get_throttled`.
2. **Framesync.** (a) Both cameras as clients of a server on another Pi;
   (b) camera 0 server, camera 1 client, plus a client on another Pi. Check
   `SyncReady` arrives on every client, then `analyse_framesync.py` across
   all three cameras (detrended p95). Repeat 1 at the chosen settings with
   sync on: the sync client is the one that drops.
3. **With Hailo** (for the later type): two processes through the HailoRT
   multi-process service, yolov8 and the LP model, infer every frame and
   every 2nd.
4. **Power**: 2 h at the chosen settings plus an export, on a PoE HAT.

Outputs, recorded here and in `docs/HARDWARE_NOTES.md`: the highest pixel rate
per camera with zero sync-client encoder drops (cap = that with headroom),
whether two clients per Pi work, settings to lock off.

## Step 1: the module type

- `src/modules/variants/dual_camera/`: `dual_camera_module.py`
  (`DualCameraModule(CameraBase)`), `dual_camera_config.json`, `variant.conf`.
- `CameraBase` takes a camera index: `Picamera2(camera_num)`; default 0, so
  every other variant is unchanged.
- Module ID: `dual_camera_<mac4>_c0` / `_c1` (`generate_module_id` gets an
  optional suffix). Separate active config, recording directory and MJPEG
  port (8080 / 8081) per index.
- systemd template unit (`saviour@0`, `saviour@1`) written by
  `saviour-config` / `setup.sh` / `mend.sh` for this type; the camera index
  comes from the instance name.
- **Primary/secondary**: only index 0 does the Pi-wide jobs: PTP health and
  `ptp4l`/`phc2sys` restarts, system health, self-update, mend, reboot.
  Index 1 skips them and reports index 0's PTP state. Update and reboot
  commands from the controller go to index 0 and restart both.

## Step 2: caps built into the type

- Class constants on `DualCameraModule`, numbers from step 0:
  `MAX_PIXEL_RATE` (width x height x fps, per camera) and `MAX_FPS`; plus a
  list of locked settings (candidates: software 90/270 rotation, bitrate
  above X, `hailo.infer_every_n=1` for the Hailo type).
- Enforced three ways:
  1. clamped in `_configure_camera` beside the sensor-mode clamps, with a
     warning;
  2. rejected when config is set (Socket.IO and `PATCH
     /api/v1/modules/<id>/config`), with a reason the UI shows;
  3. reported in the module status (`camera_limits`), so `CameraConfigCard`
     greys out resolution / fps / sensor-mode options over the budget. No
     numbers hard-coded in the frontend.
- Later, if wanted: a budget shared across both cameras (one can go higher
  while the other runs lighter), each process reading its sibling's active
  config on the same Pi. Fixed per-camera caps first.

## Step 3: framesync roles

- If two clients per Pi work: nothing to change, the election treats each
  camera as a module.
- If not: `reconcile_framesync` treats a dual-camera Pi as one unit: its
  camera 0 may be server or `none`, camera 1 client of a local server only;
  the controller warns when a rig has two dual-camera Pis with sync on.
- Either way, the server leaving now costs both cameras on a client Pi;
  check the watchdog restart (~1 min) brings both back.

## Step 4: UI

- Module lists and cards group the two cameras by Pi ("camera 1 of 2 on
  10.0.0.x"); reboot / update / power warnings say both cameras are affected.
- System → Network: `network_overview.py` builds one host row per IP with a
  single `module`, so the second camera on a Pi overwrites the first (found
  2026-12-09 by the screenshot harness: the mock has two modules on one IP).
  Make `module` a list per host and show both. The row key in
  `NetworkPanel.jsx` already includes the module id.
- Camera card shows the caps (step 2) and why an option is greyed out.
- Rig profiles (`rig.expected`): `dual_camera` counts as two cameras; Quick
  setup previews both.
- Mock socket (`dev:mock`) gets a dual-camera Pi so the UI can be built
  without hardware.

## Step 5: `dual_hailo_camera` (later)

After step 0.3: HailoRT multi-process service enabled by the type's
`variant.conf`, each process opening the NPU through the scheduler, lower
caps, `infer_every_n` floor, AI tab notes the NPU is shared and shows the
per-camera inference rate.

## Accept tests

- 2x cameras at the cap for 24 h with sync on: zero encoder drops on both,
  framesync p95 within the single-camera figure, no throttling.
- Kill camera 1's process mid-session: camera 0 keeps recording; camera 1
  restarts and the controller records the gap.
- Config over the cap is clamped to it from the UI and the REST API
  (decided 2026-12-11; checked: 60 fps at 1080p -> 43).
- Compose and NWB export of a session with a dual-camera Pi and a
  single-camera Pi.
