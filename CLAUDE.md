# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

SAVIOUR (Synchronised Audio Video Input Output Recorder) is a modular, PoE-networked multi-sensor recording system for rodent behavioural research. Each Raspberry Pi 5 on the network runs either as the **controller** or as a **module** (camera, microphone, TTL, RFID, etc.).

## Commands

### Python backend

```bash
# Activate the virtual environment first
source env/bin/activate

# Run tests — testpaths already covers src/controller/tests, src/modules/tests,
# and src/tests, so plain `pytest` runs everything:
pytest
pytest src/controller/tests/test_facade.py   # single file

# Lint — ruff is a dev dependency (pip install -e ".[dev]") and is what CI runs
ruff check .

# Type check (aspirational — strict mypy config has never passed)
mypy src/
```

`ruff check .` is a CI gate (rule set and the reasons for each ignore in `pyproject.toml`); keep it at zero. Use `# noqa: <code> -- <why>` only where the pattern is intended.

### Frontend (React/Vite)

```bash
cd src/controller/frontend
npm run dev          # dev server (proxies /socket.io to Flask on port 5000)
npm run dev:mock     # run the UI with an in-memory fake socket, no controller needed
npm run build        # production build → dist/
npm run lint
npm run screenshots  # every page/tab/config card of all 5 variants in mock mode →
                     # screenshots-out/ (index.html, report.json with console errors);
                     # --variants habitat --pages settings,system --out DIR --recording --guest
```

To check a UI change yourself, run `npm run screenshots -- --variants <v> --pages <page>` and read the PNGs. It drives the system Chromium through `playwright-core` (no browser download); `chromium --headless --screenshot` on its own hangs on this app, don't use it.

**New frontend elements: use the shared styling** in `src/index.css` instead of per-component copies: form controls (select, text/number inputs, textarea) are themed there already (zero-specificity `:where()`, so leave them unstyled unless a card needs something different); `.ui-label` for field labels, `.ui-fields` for a label/value grid, `.ui-btn` (`--primary`, `--go`, `--danger`, `--small`) for buttons.

**After making any frontend change, run `npm run build`** so the user can review the result (they don't run a dev server themselves). Deploys, `mend.sh` and `saviour-config` build as the checkout's owner and hand back root-owned files (fixed 2026-11-16); if `EACCES`/`unlink` errors under `dist/` still appear, `sudo chown -R $(whoami) src/controller/frontend/{dist,node_modules}` then rebuild, rather than deleting `dist/` outright.

### Analysis tools

```bash
# env2 is a second venv for analysis scripts that need pandas
# (numpy IS in the main env; only pandas is omitted to keep module installs light)
source env2/bin/activate

# Framesync analysis — compare per-frame timestamp CSVs from a session date dir
python3 tools/analyse_framesync.py /path/to/session/date_dir

# Frame-aligned side-by-side video — checks PTP quality, strips pre-stage frames,
# computes per-camera skip, calls ffmpeg
python3 tools/make_aligned_video.py /path/to/session [--output out.mp4] [--layout side|stack|grid]

# Compose a layout video from a session's cameras — no PTP sync_mode required,
# aligns by each camera's own per-frame timestamp; OpenCV only, no ffmpeg dep
python3 src/controller/video_compose.py /path/to/session/date_dir [--output out.mp4] [--layout auto|loom]

# APA: track the rat offline from the recorded video (main env; numpy + OpenCV),
# test it against the session's shock-zone config and shock_events.csv →
# track.csv, summary.json (time in zone, entries, latency, max avoid, pulses
# in/out of zone), trajectory.png, timeline.png, debug_frames.jpg
python3 tools/apa_track.py /home/pi/controller_share/<session>/<DATE> [...] [--out DIR] [--skip-s N]

# Rat USVs: first-look call detector on a session's AudioMoth FLACs (main env;
# numpy + soundfile + matplotlib, no ffmpeg; needs 192 kHz). Whitened,
# smoothed spectrogram; a frame counts when loud, tonal and narrow (peak vs
# both ±8 kHz sides); 50 kHz calls searched 35-95 kHz, 22 kHz calls only as
# long steady tones (movement noise fills 18-30 kHz) → <out>/<mic>_calls.csv
# (incl. PTP wall time), _summary.json, _timeline.png, _gallery.png, _busiest.png
python3 tools/usv_detect.py /path/to/session/<DATE> [--out DIR] [--contrast-db 8.5] [--window START END]
```

```bash
# File a session by module group (habitat box: set module.group = "B01" on
# that box's cameras) as hard links + index.csv, original tree untouched;
# microphone files follow their AudioMoth label when it names a group
python3 tools/session_by_group.py /home/pi/controller_share/<session> [--index-only] [--out DIR]
```

```bash
# NWB export of a session folder (same converter as Post-processing → NWB
# export; needs pynwb: `pip install -e ".[nwb]"`). On the controller the page
# installs it into its own env-nwb venv (sees the main env's packages via a
# .pth). Video is linked by relative path, audio embedded.
python3 tools/export_nwb.py /path/to/share/<session> [--species "Rattus norvegicus"] [--subject-id R7] [--no-audio] [--output out.nwb]

# DANDI check of an .nwb (nwbinspector, DANDI config + subject ID check; run
# after every page export, report saved as <file>-inspection.json)
env-nwb/bin/python -m src.controller.nwb_inspect /path/to/share/<session>/<session>.nwb [--json]
```

```bash
# Lightning Pose → Hailo for hailo_camera (docs/readthedocs/hailo_pose_conversion.md):
# export-onnx where lightning-pose is installed; compile-hef + eval-quant on x86 with the DFC
python tools/convert_lp_pose_to_hailo.py export-onnx --checkpoint M.ckpt --config config.yaml --out-dir out/
python tools/convert_lp_pose_to_hailo.py compile-hef --onnx out/M.onnx --calib-dir DIR [DIR...]
python tools/convert_lp_pose_to_hailo.py eval-quant --onnx out/M.onnx --har out/M_quantized.har \
    --labels CollectedData.csv --frames-root PROJECT --split-from predictions.csv
# LP's own outputs as test fixtures (src/modules/tests/fixtures/lp_reference_*.npz)
python tools/lp_reference_outputs.py synthetic | model --checkpoint M.ckpt --config config.yaml
# On the camera Pi (pause its inference first: hailo.infer_enabled=false): accuracy
# vs hand labels (held-out split recomputed as prepare_lp_pooled.py chose it) and
# per-stage throughput on a video, through the camera's own detector + decoder
env/bin/python tools/lp_hailo_bench.py frames --labels-dir training_labels [--out DIR]
env/bin/python tools/lp_hailo_bench.py video --video test_cam1.mp4 [--overlay] [--out DIR]
```

```bash
# Automated camera-config × framesync sweep — needs only `requests` + key-based
# SSH to the controller (no env2). Drives PATCH /api/v1/modules/<id>/config +
# the session lifecycle, SSH-pulls each session's framesync_report.json /
# _recording.json, ffprobes the .ts, writes results.csv + a mean/sd pivot.
# Snapshots + restores both cameras' config. Used to characterise the
# hailo-inference-load vs sync-client-frame-drops relationship.
SAVIOUR_TOKEN=<admin-pw-or-token> python tools/framesync_sweep.py \
    --repeats 5 --fps 30 --duration-min 1 --out ./sweep_run1
```

### Installation & role assignment

```bash
./setup.sh              # full system setup (run once per device)
sudo saviour-config     # assign role (controller | module) and type — interactive TUI
saviour-status          # read-only overview (services, PTP, share, sessions; on the
                        # controller one row per module + other DHCP clients); --json
```

## Architecture

### Two-role system

Every device runs one of two roles, set in `/etc/saviour/config`:

- **Controller** (`src/controller/`) — PTP grandmaster, mDNS service discovery, ZeroMQ command hub, Flask+SocketIO web interface on port 5000, recording session orchestration, file export queue to Samba/NAS.
- **Module** (`src/modules/`) — PTP slave, registers via Zeroconf, connects to the controller's ZeroMQ sockets, records to `/var/lib/saviour/recordings`, exports files to the controller's Samba share.

Concrete implementations live under `src/controller/variants/` and `src/modules/variants/`. Each subclasses the abstract `Controller` or `Module` base class.

### Inter-service communication

ZeroMQ **ROUTER/DEALER** for controller→module commands; modules publish status/heartbeats on PUB/SUB:

- Controller binds a ROUTER socket (port 5555); each module connects a DEALER socket with its `module_id` as the ZMQ identity and sends a `"hello"` frame on connect to register. Tracked in `_connected_dealers`; heartbeat timeout evicts a module via `remove_dealer()`.
- Modules publish on `status/<module_id>` (PUB, port 5556); controller SUBs to all topics.
- **Actual wire format**: commands are plain strings `"{command} {json_params}"` routed by identity; status messages are JSON dicts with `type`, `timestamp`, `module_id`, `module_name` plus type-specific fields. No envelope, no `msg_id`, no ack correlation.
- ⚠ `docs/PROTOCOL_V1.md` is **aspirational, not descriptive** — it documents PUB/SUB `cmd/` topics and a `msg_id`/ack/retry envelope that were never implemented. Do not use it as a reference for the current protocol.

### Config layering

JSON config is merged in three layers: `base_config.json` → `active_config.json` → `.env` overrides. Keys prefixed with `_` are internal defaults not meant to be user-overridden. The `Config` class in `config.py` handles this for both sides.

### Module command system

Module methods decorated with `@command()` are auto-registered as remotely callable RPCs. `@check()` registers status/health reporters. Commands are dispatched by the `Communication` class when a matching message arrives.

### Frontend↔backend

The React frontend communicates with Flask exclusively via **Socket.IO** (not REST). The Flask server emits module state, health, and recording events; the frontend sends commands back as Socket.IO events. The Vite dev server proxies `/socket.io` to `localhost:5000`.

**REST API for external programs** (not the frontend): `src/controller/rest_api.py` is a Flask blueprint at `/api/v1` — a thin bearer-authed layer over the same `ControllerFacade` the Socket.IO handlers use, for an experiment controller (pyControl etc.) on the LAN to read state or start/stop recordings. Bearer token = the shared admin password; plain HTTP (no TLS), consistent with the threat model. Full reference: `docs/REST_API.md`. The older `/facade/*` routes (incl. `send_command`, the arbitrary-command escape hatch `/api/v1` omits) are unchanged.

The frontend variant (basic / loom / apa / habitat / acoustic_startle) is selected at build time via the `VITE_VARIANT` env var, which `saviour-config`'s `build_frontend()` writes; `vite.config.js` resolves the `virtual:active-app` alias to `src/${variant}/App.jsx`. Switching rigs means re-running the build with a different `VITE_VARIANT`, not editing source. Dashboard cards are a registry: types in `src/shared/dashboard_cards.json` (the controller validates saved views against it), shared cards in `basic/dashboard/cards.jsx`, a variant's own cards and ready-made views in `src/<variant>/dashboardCards.jsx` (alias `virtual:variant-cards`); a new card needs no edit to `Dashboard.jsx`. `basic` doubles as the shared component library — `apa`/`habitat` `App.jsx` import pages straight from `../basic/`.

### Key source files

| File | Purpose |
|------|---------|
| `src/controller/controller.py` | Abstract `Controller` base class |
| `src/controller/facade.py` | `ControllerFacade` — internal API for intra-component calls |
| `src/controller/web.py` | Flask server + all Socket.IO event handlers (~4,600 lines; blueprint split is post-v1.0) |
| `src/controller/rest_api.py` | `/api/v1` Flask blueprint — bearer-authed REST for external experiment controllers (see `docs/REST_API.md`) |
| `src/controller/system_update.py` | Self-update primitives (git fetch/reset as the checkout owner, stage-zip, snapshot, module notify, build+restart) — used by `POST /api/v1/system/update` and the web UI update handlers |
| `src/controller/modules.py` | Tracks discovered module states |
| `src/modules/module.py` | Abstract `Module` base class (god object — config, export, PTP, recording, health, network, commands, lifecycle) |
| `src/modules/facade.py` | `ModuleFacade` |
| `src/modules/export.py` | Samba-based file export, config export, traffic shaping |
| `src/modules/config.py` | Config layering: base → active, `set_all`, `save_active` |
| `src/modules/camera_base.py` | Shared camera base (recording, framesync, MJPEG preview) |
| `src/modules/variants/microphone/microphone_module.py` | AudioMoth recording + monitoring stream |
| `src/modules/variants/template/` | Boilerplate for a new module type |

### Module types

`camera`, `microphone`, `ttl`, `rfid`, `apa_camera`, `apa_arduino`, `sound`, `habitat_camera`, `hailo_camera`, `basler_camera`, `dmx_lighting`, `dual_camera` (one module process per camera connector: camera 1 runs as `saviour-cam1.service`, `PartOf` `saviour.service`) — each under `src/modules/variants/<type>/`.

## Driving the live fleet (agents)

The main way to test against real hardware. The desk fleet's controller is `10.0.0.1`; this dev machine reaches it directly over SSH (`pi@`, key-based).

**Check where you are first:** a session may run *on* the controller itself (`hostname` is `*-controller-*`, `ip -br addr` shows eth0 `10.0.0.1`). There, don't SSH to `10.0.0.1` (it isn't in `known_hosts`, so non-interactive SSH fails with `Host key verification failed`); run the `sudo cat` + `curl` calls below directly.

- **Find modules:** `GET /api/v1/modules` (id, type, ip, status, version), or `/var/lib/misc/dnsmasq.leases` on the controller. Module SSH is `pi@<ip>`. A re-imaged Pi on a reused IP has a new host key (hostname `saviour-unprov-*`): ask the user before replacing a `known_hosts` entry.
- **Auth without moving the password:** the bearer token is the admin password in `/etc/saviour/admin_credentials` (root-only). Run `curl` *on the controller*, reading it there with `sudo`, so it never leaves the box. Flask binds `10.0.0.1:5000` only (eth0), **not** `127.0.0.1`. Keep a helper at `/tmp/sv.sh` (`/tmp` is wiped on reboot, so recreate it if missing):
  ```bash
  PW=$(sudo cat /etc/saviour/admin_credentials | tr -d "\n"); B=http://10.0.0.1:5000
  curl -s -H "Authorization: Bearer $PW" "$B/api/v1/state"                       # GET
  curl -s -X POST -H "Content-Type: application/json" -H "Authorization: Bearer $PW" \
       -d '{"command":"set_camera_crop","module_id":"<id>","params":{...}}' "$B/facade/send_command"
  ```
- **Useful calls:** `GET /api/v1/state` (controller version, session counts), `GET /api/v1/modules`, `GET|PATCH /api/v1/modules/<id>/config`, `POST /facade/send_command` (any `@command()` on a module; `/api/v1` deliberately has no equivalent). Full reference: `docs/REST_API.md`.
- **See what a camera sees:** `http://<module_ip>:8080/snapshot.jpg` (no auth). Save it locally and read the image: that's how crop and overlay changes get checked.
- **Deploy `staging` to the fleet:** use the controller's REST API (same `curl` + bearer pattern as above, run on the controller). First `GET /api/v1/state` and stop if `sessions.active` ≠ 0, `recording` is true, or `ui_clients.admins` ≠ 0 (an admin is signed in to the web UI: tell the user and ask before going ahead). Then `POST /api/v1/system/update` `{"apply_controller": true, "deploy_modules": true}` (`202` = accepted; the connection may drop as the controller restarts): the controller hard-resets to `origin/<branch>`, rebuilds the frontend and restarts, and **every** module updates and restarts (no per-module option). It takes ~1-2 min; it's done when `/api/v1/state` answers again with a lower `uptime_s` than before (restarted) and `modules.online` equals `modules.total`. **Don't wait for `version` to change:** it is written one commit behind and a merge often leaves it unchanged, so that wait never ends. `tools/deploy_staging.sh` does exactly these steps in one go and also waits for `modules.behind` 0 (exit 0 deployed, 1 refused, 2 timed out; `FORCE=1` skips the admin check; `SYNC_ONLY=1` leaves the modules to module version sync) if a script is handier. Full reference: `docs/REST_API.md` → `/system/update`.
- **Limits:** don't change config or run commands on a module that's recording. Restarting a module's service or other `sudo` actions on modules may be refused by the permission checker; ask the user to run those.

## Conventions

- **Conventional commits** with `feat/`, `fix/`, `refactor/` branch prefixes. Branch flow: work branch → `staging` → `main`.
- **Branches stay local; the remote holds only `main` and `staging`.** Squash-merge a finished work branch into `staging` locally (`git checkout staging && git merge --squash <branch> && git commit`), with one conventional-commit message summarising the branch, push `staging` alone (`git push origin staging`), then delete the work branch (`git branch -D`: a squashed branch doesn't count as merged, so `-d` refuses). Never push a work branch or `git push --all`. Push one only when the user asks for a pull request on it (squash-merge that too), and delete it on the remote once merged (`git push origin --delete <branch>`). Releases are `staging` merged into `main` with a normal merge, not a squash, so the two branches keep shared history. After the release merge (GitHub PR), merge `main` back into `staging` (no file changes) so the tag is reachable from `staging`: otherwise `git describe`, and every module's version, keeps counting from the previous tag (v0.12 showed as `v0.11-88` until 2026-12-16).
- Python line length: 88 (ruff). Code requires **3.11+** (`match`, `StrEnum`, numpy ≥ 2.2) despite pyproject claiming py38; all deployed Pis run Bookworm/3.11+.
- Systemd-aware logging: timestamps are skipped when `INVOCATION_ID` is set (systemd sets this).
- PTP log parsing in `src/*/ptp.py`; health metrics in `src/*/health.py`.
- `src/__version__.py` is written by a **pre-commit hook** (`git describe`) so ZIP deploys carry the version — inherently one commit behind; never "fix" this with a manual bump. Hook is tracked at `scripts/git-hooks/pre-commit`; each clone must run `git config core.hooksPath scripts/git-hooks` once. If the version goes stale again, check `core.hooksPath` is set on whatever machine is committing.

## Project status & threat model

Currently **v0.12** (latest tag, 2026-12-14), targeting **v1.0 = "safe to run unattended on a closed lab LAN without silent data loss or easy compromise"**, not "hardened for internet exposure". v1.0 deliberately excludes the big structural refactors (`web.py` blueprint split, Samba→rsync, module god-object composition refactor). Exit checklist: `plans/v1.0-roadmap.md` (test D, a 72 h fault-injection soak on the desk fleet, is the release gate).

**Threat model (settled 2026-08-25):** **LAN access is the trust boundary**: anyone who can reach the network is treated as authorized, the same as SSH/physical console access. The web UI's guest/admin split stops an operator *accidentally* breaking a running experiment or leaking data, **not** a malicious LAN-resident actor. So `update_saviour` package-signature verification and the ZMQ identity-hijack path are **deliberately deferred**. A credential committed to git history is compromised regardless; those are fixed separately. The tailnet is only the owner's machines; controller services bind eth0 only (`interface.listen_on`), wlan0 is default-deny (`docs/NETWORK_FIREWALL.md`). Reach the web UI over Tailscale with `tailscale serve --bg http://10.0.0.1:5000`.

**CI:** `python-app.yml` (ruff gate + pytest) and `frontend.yml` (`npm run build` × 5 variants + `npm run lint`) run on push/PR to `main` and `staging`; `build` and `frontend-build` are required checks on `main`.

**Where things live:** completed work → **[docs/CHANGELOG.md](docs/CHANGELOG.md)** (write it up there when done). Plans for features / non-trivial fixes → one file each in **[plans/](plans/)**; when one ships, its file is deleted (substance → CHANGELOG, leftovers → backlog). Open items without a plan → **[plans/backlog.md](plans/backlog.md)**. Full hardware findings → **[docs/HARDWARE_NOTES.md](docs/HARDWARE_NOTES.md)**.

## Open work (index; detail in `plans/backlog.md` unless a plan is named)

**v0.12** tagged 2026-12-14 (dual camera, screenshot harness + UI fixes, TTL + sound rig test, correctness fixes); leftovers carried to v0.13 (UI walk-through leftovers, sound re-arm check, recording file hashing phases 1-2, dual-client framesync p95 ~69 µs) → closing note in `plans/v0.12-targets.md`.

**v0.13 scope** (agreed 2026-12-14; rig updates added 2026-12-16): recording file hashing phases 1-2, module version sync, one-button rig updates from GitHub Pages through the browser's internet (built 2026-12-16, first live with the v0.13 release: `plans/rig-updates.md`), v0.12 leftovers (sound re-arm check and UI walk-through items done 2026-12-17; dual-client framesync p95 moved to v0.14, no dual Pi on the desk rig); event triggers moved to v0.14 → `plans/v0.13-targets.md`.

**v1.0 / data loss**
- Recording liveness (roadmap A1) is code-complete; RFID and TTL liveness are not yet checked on hardware.
- Export deletes the local copy with no content check. Per-file SHA-256 (ledger at staging, `SHA256SUMS` per module folder, `tools/verify_session.py`) built and checked on the desk fleet 2026-12-14; verify-before-delete (read-back of the share copy, quarantine, `export_integrity_fault`) built 2026-12-14, clean on the desk fleet 2026-12-15, fault path (file changed after staging → quarantined, fault on the session) checked on the desk fleet 2026-12-16; a share copy corrupted at read-back is covered by unit tests only → `plans/recording-file-hashing.md`.
- `_check_ptp_health` restart-loop fix owes a 24 h habitat validation (roadmap A8).
- Module builds can drift from the controller's (nothing compares them; `ttl_888a` sat on v0.9 for two months behind failing updates): the controller's staged package becomes the rig's build, modules converge to it on connect/after updates/every 10 min (never mid-recording), mismatches show on the rig check and gate sessions. Built 2026-12-16 (`module_build_sync.py`, build = `src/shared/build_id.py` hash stamped in the package; `updates.sync_modules`, module `update.pinned`, REST `409 modules_behind` / `allow_mixed_builds`); checked on the desk fleet 2026-12-16, incl. an update deferred by a recording → `plans/module-version-sync.md`.
- `pyproject.toml`: build isolation still breaks offline `pip install -e .` in `mend.sh` (the update paths no longer run pip); also `requires-python`/mypy say 3.8, `pytest` is a runtime dep.
- Recorded rotation at 90°/270° is dropped for non-square resolutions (hardware limit); decided: rotate downstream (frontend / `video_compose`), not built.
- FrameSync sticky election, server-before-client restarts, and the wedged-camera `stop()` guard: built, awaiting validation on the APA rig → `plans/framesync-sticky-election-and-ordered-restarts.md`.
- Sync-client camera lags the server in compose (CSV rows for discarded pre-`SyncReady` frames) → `plans/multicam-frame-alignment-and-sync-provenance.md`.
- `habitat_camera`: shipped motion-trigger defaults catch 0/28 real events; a clip mid-trigger at session start exports with the next session.
- Status LED (`module.status_led_pin`, any module; on = recording, blink = hardware fault): built 2026-12-15 for the 19-inch mic rack unit (GPIO21 LED, GPIO17 piezo, `docs/HARDWARE_NOTES.md`), not yet on hardware.
- Share file layout (v0.14, before v1.0): module folders by `module_id` (name/group/labels into metadata), diagnostics (health, journal, config) in `_diagnostics/`, no brackets in segment tags, dated session names, optional project level; one shared parser for both layouts, readers switched before writers, old sessions never rewritten. Proposed → `plans/session-file-layout.md`.

**Security hardening (closed-LAN model above; details live in each plan)**
- Web UI authentication → `plans/remote-access-auth-hardening.md`.
- Camera preview stream authentication → `plans/mjpeg-stream-auth.md`.
- Keeping frames out of browser capture tools → `plans/desktop-viewer-wrapper.md`.
- Module service and network hardening → `plans/firewall-interface-scoping.md`, `plans/backlog.md`.
- SSH certificate login and per-rig login mode (`any`/`keys`/`certs`): built, set up in `saviour-config` → SSH access (`tools/ssh_ca.py`). Controller→module SSH uses each controller's own key, trusted only by its rig's modules (never a CA cert: every controller is 10.0.0.1). Hardware check and rollout open → `plans/ssh-certificate-auth.md`.
- GitHub repo settings reminders → `plans/backlog.md`.

**Reliability / UX**
- Config changes while `ACTIVE`: `save_controller_config` still ungated.
- Rapid single-delete 404 race (root cause unknown) and a bulk `DELETE /api/v1/sessions` route; multi-select delete itself is done → `plans/backlog.md`.
- TTL: edge timestamps on the Python callback path → `plans/ttl-kernel-timestamping.md`; hardening (PR #385) and the `external_host` module still need an on-device pass → `plans/backlog.md`.
- pyControl visibility → `plans/pycontrol-live-event-bridge.md`.
- Session protocols: modules advertise actions/events; a session carries timed steps (run by each module on its PTP clock; TTL and sound first) and later controller-side event rules (APA shocking as the first case), with `record` as a span so a plain session is the default protocol; plus a planned-vs-actual session timeline (Gantt) view. TTL slice built and validated on the desk rig (2026-11-16: `scheduled` pin mode, edges ~0.04 ms late, no drift over 30 min). Protocols live in a named library on the controller (`protocol_library.py`; designer modal with step table, Gantt preview and Test routine, JS twin of `src/shared/session_protocol.py`) and are **picked per session** in the New Session form (2026-11-17): the session keeps a copy and the controller sends it with every `start_recording` (`protocol` + `protocol_start_at`); `ttl.protocol` in module config is no longer run, and the TTL card only checks/tests. A step can drive several pins (`params.pins`, 2026-11-24) and the designer shows pin labels; random gaps are drawn identically on every module. Sound `play` steps run on the sound module in the same protocol (2026-11-24: card/outputs detected and reported, one held-open output stream mixing sounds in at their deadline); not yet on hardware, latency to calibrate. Next a rig check end to end (TTL + sound), role targets, the after-session planned-vs-actual timeline → `plans/session-protocol.md`. A **Protocols page** (sidebar, every variant) hosts the designer, checked against the whole rig (2026-11-26, phase 1); the editor is by line (protocol `outputs` picked from Scheduled TTL lines and sound outputs, steps numbered per line, repeats as trial blocks, other-mode lines as grey timeline rows); next requirements saved with each protocol, a module capability manifest the designer builds its actions and parameters from, rows per TTL line / sound output, sound steps from the library rendered at step length → `plans/protocol-page.md`.
- Habitat RFID: replacing the standalone Pi 4 logger (72-unit Trovan bus). The `rfid` module now logs every read to a local SQLite store and syncs it to MariaDB (settings on the controller config RFID DB tab, schema `docs/sql/rfid_schema.sql`). Built, not yet on the bus or a real server; zero-ID reads not yet understood → `plans/habitat-rfid-db-sync.md`. `rfid.mock.enabled` runs the module on a simulated bus (no reader; separate store, never synced) for frontend work.
- Habitat RFID gate mapping: the habitat **Gates** page (layout, walk-through check, guided mapping run with checks + change log; `variants/habitat/gate_map*.py`) is built, not yet run on the habitat bus (its Simulated bus panel plays a run by hand, antenna by antenna, against an `rfid` module with `rfid.mock.enabled` or in `dev:mock`; the real code end to end in `test_gate_map_simulated_bus.py`); session snapshot, MariaDB mapping table and gate health remain → `plans/rfid-gate-mapping.md`.
- Habitat layout model (folding in the researchers' Habitat Hub): box naming is now letter = row, number = column (2026-11-06), so `gate_map.py`'s column-letter naming and in-line gates must be reworked before the first mapping run; then animal/tag registry, tunnels/beams/open panels/one-way doors, dated layouts with Hub-format export → `plans/habitat-layout-model.md`.
- Habitat dashboard (the dashboard builder since 2026-12-16: `live-map` and `lighting` cards, ready-made Habitat overview and Monitor views): live map (cameras, every gate read, per-box AudioMoth meters) and Placement panel (camera name = box, mic module name = column, AudioMoth label = box in that column; bulk import, change log; `variants/habitat/placement.py`). Built; `audio_levels` seen on the desk rig, no placement saved on hardware yet.
- APA automated shocking: the grid's armed/disarmed state (arms at recording start) and the shock mode (manual/auto/dry_run) live on the controller (`variants/apa/shock_automation.py`), the `apa_arduino` module only pulses while told to. Validated on the rig (2026-11-16); detector accuracy work and protocol placeholders → `plans/apa-rat-detector.md`.
- Habitat DMX lighting module (`dmx_lighting`): Enttec DMX USB Pro driving 32 dimmed LED strips (visible + IR per compartment), day/night cycle with sunrise/sunset ramps, schedule + patch edited in the frontend, runs independently of sessions and the controller (joins sessions only to log a lighting CSV; config editable while recording), waits for a trusted clock, overrides always expire. Built and tested against a mock widget; not yet on hardware, and the patch waits on decoder details from the installer → `plans/dmx-lighting-module.md`.
- Habitat simulator: the habitat `dev:mock` runs on 10 simulated tagged rats (16 cameras with rendered frames, 4×4 AudioMoth levels and spectrograms, gate reads, lights, from one deterministic model, `src/mock/habitatSim/` + `mock-server/`, parameters `src/shared/habitat_sim.json`). Step 2 (simulated sessions with ground truth for testing analyses) not started → `plans/habitat-simulator.md`.
- Lightning Pose on `hailo_camera`: a single-view LP model (`tools/convert_lp_pose_to_hailo.py` → `.hef` + `.json` sidecar, uploaded on the AI tab) runs on every frame and writes `kp_<name>_x/_y/_conf` into the timestamp CSV on the inferred frame's row (`modules/lp_decode.py` reproduces LP's soft-argmax). Built 2026-11-25; first real model (9 habitat views pooled, `prepare_lp_pooled.py`, ResNet-50 384x640) trained, exported and compiled for hailo8l 2026-11-30, 8-bit within 2 px of float on held-out frames; on `hailo_camera_0fcc` 2026-12-01 (curated `rat_lp_384x640`): held-out median 15.9 px on the chip, ~29 frames/s with windowed decode; `lightning_camera` is gone → `plans/backlog.md`, `docs/readthedocs/hailo_pose_conversion.md`.
- LED strips on the TTL module (2026-12-01; PIO + RGBW 2026-12-05): addressable strips (`ttl.led_strips`) driven by the kernel's `ws2812-pio` overlay (default; any GPIO, up to 4, `/dev/ledsN`) or an SPI bus each, run by the protocol's `leds` and `flash` steps (incl. `white` for RGBW); the module writes their boot lines itself and the card offers a reboot (2026-12-07) on their own thread beside the pin edges, logged in `_leds.csv`; TTL card LED strips tab and designer lines. Our strip is **RGBW (SK6812), not WS2812B** (bench 2026-12-05, `docs/HARDWARE_NOTES.md`). Built and tested against mock strips; not yet on a module (PIO write/latch timing, `count` vs `num_leds`, two strips in frame on video) → `plans/ttl-led-strip.md`.
- TTL enclosure (2026-12-07): panel enclosure with hardwired BNC SYNC / REC outputs plus an OPTION BNC (start pulse, clock, … picked on the card), a protected BNC input, up to four buffered NeoPixel outputs, power bus, I2C/UART headers and screw terminals for the rest, plus an enclosure profile so the TTL card shows connectors and locks hardwired uses (and per-pin polarity). Planned, nothing built → `plans/ttl-enclosure.md`.
- Dual-camera module (`dual_camera`): built 2026-12-10 (one process per camera, `saviour-cam1.service` PartOf `saviour.service`, caps 2304x1296@30 / 60 fps per camera from the bench); on the desk rig 2026-12-10/11 at the cap (0 drops without a watched preview, monochrome in the ISP), 24 h run and kill test pending; framesync with two clients on one Pi untested → `plans/dual-camera-module.md`.
- Camera view model (mode → crop in sensor px → output scale → fps, one view editor; old configs migrated to the view they record): built 2026-12-11, not yet checked on a CM3 + HQ camera, a framesync client or migrated APA/Loom configs → `plans/camera-mode-crop-model.md`.
- All-in-one mode: controller + camera module(s) on one Pi over loopback (full UI, local clock with the PTP gate skipped, local export, USB copy, optional Wi-Fi AP with a per-device passphrase) for pilots and rooms without a rig; a standalone camera with its own GUI was considered and rejected. Proposed, after dual camera → `plans/all-in-one-mode.md`.
- New rig kit (the goal behind event triggers + rig templates, agreed 2026-12-11): a new rig = existing frontend elements in a template + optional rig cards (registered by folder, build-time) + a module type declaring settings schema, actions and triggers; no core edits. Settings schema renders the generic card and validates in the module; conformance test; worked example (lever + dispenser) and author's guide → `plans/new-rig-kit.md`.
- Event triggers (v0.14): modules advertise triggers (zone state, TTL edge, RFID read) as well as actions, and a protocol maps them with rules (on event / while state, dwell, refractory, enabled per block, dry run); local on the module when trigger and action share it (Loom stimulus), routed through the controller otherwise (APA shocking first). Proposed, nothing built → `plans/event-triggers.md`.
- Rig templates: one frontend build, the five variants become template files (pages chosen, dashboard views from the drag/resize builder, required widgets, expected hardware) picked at runtime by `rig.template`; save/export/import for labs. Proposed, after event triggers → `plans/frontend-rig-templates.md`.
- APA shock current: a free number field; values off the 0.02 mA grid are floored and values over the 1.0 mA firmware cap keep the old setpoint, all silently → `plans/apa-shock-setpoint-validation.md`.
- System page **Sync** and **Network** tabs (PTP + framesync; every DHCP lease/ARP host with ping, module link counters): built, not yet viewed on the rig; live client lock (offset from the server per heartbeat, drift warning while recording: `framesync_live.py`, 2026-12-01) not yet run on the rig; Network leftovers in `plans/backlog.md`.
- Rig profiles: each rig type expects a hardware set (`rig.expected`, defaults per variant, editable on the controller config **Rig** tab); `rig_check.py` flags missing/faulty modules live (banner on every variant, System block, session-start confirm, session record, `rig` on `/api/v1/state`, daily alert). Built 2026-11-20, not yet on the rig or viewed in a browser; roster persistence (name a never-seen module) and habitat-by-layout remain → `plans/rig-expected-hardware.md`.
- TTL pin uses (2026-11-27): each pin has a **Use** on the TTL card (Sync line = pseudorandom, Experiment marker = new `experiment_marker` mode, active for the whole recording, Protocol output = `scheduled`; start pulse / event input / regular pulses / clock / manual under More); the use follows from the mode (`src/shared/ttl_applications.json`). A sync line can name its system (`ttl.pins.<gpio>.system`: `open_ephys` / `neurologger`), and the module's application (`ephys_sync` / `neurologger_sync` / `mixed`) is worked out from that (older configs' `ttl.application` still counts for a sync line with no `system` key); "Used for" is gone. Wiring guide and "Seen in Open Ephys" confirmations (`ttl_lines.py`, 7-day expiry), **External sync** on sessions (None / Ephys / Neurologger) with conditional rig items (`when: "ephys"|"neurologger"`), declared sync pin in `ephys_data`. Not yet viewed in a browser; neurologger guidance and a loopback check on Test line remain → `plans/ttl-applications-ephys-sync.md`.
- Quick setup: an on-demand button (Settings / System pages) opening a step-by-step modal: rig type, external sync default, expected modules (add to the list), each module's preview with Looks OK / Open settings, sync lines, summary; last run kept and copied into session metadata, never enforced. Built 2026-11-20 (all three phases, incl. adding expected items, the sync-lines step and the session metadata copy), not yet run on the rig or viewed in a browser → `plans/rig-quick-setup.md`.
- Field install leftovers: live mic spectrogram blip (waiting on evidence from the site) and the exposure warning overlapping the timestamp → `plans/backlog.md`.
- Per-AudioMoth settings: gain per AudioMoth built (not yet confirmed on the rig); internal/external mic chosen per AudioMoth (default external when present; dropdown not yet used on the rig), internal for the sync self-test (one calibration serves both inputs, measured with an EM258); per-device sample rate/filter → `plans/per-audiomoth-settings.md`.
- AudioMoth noise: room noise reporting (band L90/L10, tonal lines, impulses; live + per session) and characterising PoE HAT / switch / supply noise (`noise_selftest` load steps, dummy-plug and power-swap survey). Planned, nothing built → `plans/audio-noise-characterisation.md`.
- Spectrograms (monitor + post-processing): custom colour palettes and per-band colouring (rat aversive 18–32 / appetitive 45–96 kHz, grey outside the bands), exportable custom palettes, ffmpeg colour schemes replaced. Phase 1 (shared palettes + live monitor bands) built, not yet on the rig; post-processing next → `plans/spectrogram-palettes-and-call-bands.md`.
- Sound library: output Test buttons; phase 1 (upload analysed before adding: level, rate, clipping, clicks, band, waveform + spectrogram; library on the controller mirrored to every sound module by hash; band-limited resampling replaced the aliasing `np.interp`; per-module peak/length limits, module-enforced only) and phase 2 (generator v2: tone, white/pink/brown/blue/violet noise with band + notch and recorded seed, single click, AM, sweep; level = plateau RMS, click = peak; live preview with browser playback; rendered once to a file with its parameters; repetition is the protocol's job; library split into uploaded recordings and built sounds (recipes)) built 2026-11-26; agreed next: recipes rendered on the module at each protocol step's length, recordings cut/looped. Not yet used in a browser; next session hashes, dB SPL calibration, output rate above 48 kHz → `plans/sound-library.md`.
- Post-Process page layout: for the selected session, a Jobs list (videos, NWB file, ephys alignment / accelerometer; running first, newest first) and a **New job** modal (Compose video / NWB export / Ephys alignment tiles, then the tool's form; Edit a copy / Export again reopen it with saved settings); Simple compose (cameras, layout, per-mic Audio / Spectrogram toggles, headstage, whole/part) beside the Advanced canvas editor; ephys sessions put Ephys first. Built 2026-11-23, jobs list seen in the mock (2026-12-09 screenshots); next one jobs indicator, then USV detection, APA tracking and a sync/QC card as job types, and ephys + accelerometer in NWB → `plans/post-process-page-layout.md`.
- Post-process pipelines: steps that run as a session's files arrive (each segment / day / session end, scoped per group), on the controller (light, low priority) or on external workers that pull jobs over REST with a scoped token; webhooks for notifications. Proposed, needs the post-process job runner first → `plans/post-process-pipelines.md`.
- Post-Process compose layout editor: phases 1-2 (canvas, camera + spectrogram tiles, templates, timeline range + speed) shipped; next event/text tiles, saved templates → `plans/compose-layout-editor.md`. Habitat campaigns (16 cams, sparse clips, box map, jobs issued to the habitat server) are later → `plans/habitat-post-processing.md`.
- Ephys headstage accelerometer (`A1_AUX1-3` in the uploaded Open Ephys data): recording choice (`ephys_data.py`: the recording that overlaps the session, sync pin auto-detected) and phase 1 (`ephys_accel.py` → `_ephys/accel/<port>/`, Accelerometer section + charts on the Ephys panel) built, not yet run on a controller; phase 2 (`accel_trace` / `orientation` compose tiles, `accel_tiles.py`) built and checked only on a stand-in session with a fudged clock model; next a real headstage + camera session for its accept tests → `plans/ephys-accelerometer.md`.
- A/V sync: audio is now anchored on PipeWire's reported stream latency (`LAT` sidecar lines) minus a per-AudioMoth offset that `sync_selftest` measures and stores (`audiomoth_sync_offsets_ms`); in a real session that put each buzz within 0.1 ms of its trigger (was +20 ms). Not yet calibrated on the rig or checked on another day; the camera's own placement (~+4 ms, start-of-exposure stamps) is the remaining A/V term → `plans/audio-video-sync-residual-validation.md`, `docs/AV_SYNC_TEST.md`.

**Maintenance / architecture**
- One module-status dispatch table (left over from the pre-v1.0 cleanup); the last unsupervised controller threads; gap causes `plan_window`/`ptp_regressed` → `plans/backlog.md`.
- No ZMQ correlation IDs; `docs/PROTOCOL_V1.md` stale; small latent bugs listed in the backlog.
- After v1.0: `Module` god object, `web.py` blueprints, Samba → rsync, invariant variant launcher, telemetry, habitat-scale UI (design docs in `docs/`).
- In-flight / unvalidated-on-hardware features (REST API under load, compose/ephys, basler, occupancy trigger, cadence check, ML training pipelines): `plans/backlog.md` → "In-flight".

## Hardware gotchas (condensed; full findings in `docs/HARDWARE_NOTES.md`)

- **AudioMoth:** the USB device name encodes the sample rate, so after `configure_audiomoth()` any stored PulseAudio device ID is stale; re-discover. Usable bandwidth is well below Nyquist (~5 kHz at 48 kHz, ~70 kHz+ at 192 kHz); 192 kHz is the only rate for USV work. Monitoring and recording are separate recorders on one device by design. USB Microphone firmware is a microphone only with the switch at DEFAULT/CUSTOM (USB/OFF = config device `10c4:0002`); flash from the Pi with `tools/audiomoth_flash.py` (power-cycle the unit after).
- **Controller clock:** `phc2sys` disciplines it, so `timedatectl set-time` fails while NTP is on; `set-ntp false` → set → `set-ntp true` in a try/finally.
- **Hailo:** `dkms` must be installed before `hailort-pcie-driver` (ordered in `variant.conf`). Fix a broken Pi with `apt install dkms && apt install --reinstall hailort-pcie-driver && reboot`. Diagnose: `lspci | grep -i hailo` → `lsmod` → `dmesg` → `dkms status`; confirm 8 vs 8L with `hailortcli fw-control identify`.
- **Sound HATs:** HiFiBerry DAC8x = 8 ch / 4 stereo outputs, but its overlay uses a dummy codec, so the card appears even with no board fitted; Pi DAC Pro = 1 output, probed over I2C. Output count from ALSA `--dump-hw-params` (`sound_hardware.py`).
- **Pi 5 PoE power:** NVMe controllers need `nvme_core.default_ps_max_latency_us=0` (APST wedges the drive); every Pi needs `PSU_MAX_CURRENT=5000` in the EEPROM (PoE HATs never negotiate USB-PD). `setup.sh`/`mend.sh` apply both; `mend.sh` writes `/run/reboot-required` and exits 10 when a reboot is needed (`--reboot` to do it).
- **journald:** RPi OS ships a `Storage=volatile` drop-in; ours is `/etc/systemd/journald.conf.d/99-saviour.conf`. Every session exports a journal snapshot; diagnostics bundles include the previous boot.
- **"Pi needed a power cycle" checklist:** `journalctl --list-boots` → `journalctl -b -1 -k -g nvme` → `vcgencmd get_throttled` → `rpi-eeprom-config | grep PSU_MAX_CURRENT` → NVMe `power/control` and `default_ps_max_latency_us`.
- **Background OS jobs on modules:** PackageKit (the desktop panel's daily update check) is masked and the apt-daily timers disabled (`saviour-config`, `mend.sh`): they stalled capture on a loaded camera. Watch for any new daily job when chasing a time-of-day stall.
- **Offline detection:** ungraceful disconnects send no mDNS goodbye; the 90 s heartbeat timeout (`modules.py`) is the only signal, and only after a first heartbeat.
- **PTP topology:** fleet switches are plain L2 (no transparent clock), so hop count and bulk traffic add uncorrected jitter. Fix by wiring, never code: controller + share on one switch, ≤2 hops to any module, no third switch in the PTP path (link habitat switches SFP-to-SFP), building uplink on an edge port; beyond that, PTP transparent-clock switches.
- **Camera framesync** (`camera.sync_mode` server/client/none, libcamera software sync over UDP):
  - Kept on by default (2026-10-02). With libcamera 0.5.2 a client whose server vanishes, or which starts while its server is restarting (`Camera frontend has timed out!`), stops delivering frames, and a later `Camera.stop()` then freezes the process holding the GIL. `_configure_camera` skips `stop()` on a camera with no frames since its start and exits for a systemd restart (~13 s); otherwise the systemd watchdog (`WatchdogSec=60`, `src/shared/sd_watchdog.py`) restarts it; the controller re-arms and records the gap. FrameSync reconcile is deferred while a camera records, keeps the elected server (sticky), and changes clients only after the server confirms.
  - `SyncTimer` very negative = synced long ago (fine); it says nothing about lock afterwards. Live lock comes from the heartbeat `frame_clock` fits: `framesync_live.py` warns (recording health, source `framesync`) when a client's offset from the server moves >1 ms during a recording. A fixed per-session inter-camera phase offset (0-8333 µs at 120 fps) is normal; calibrate from `framesync_per_frame.csv`. At 120 fps on Camera Module 3 the client can't phase-lock.
  - PTP start gate: `recording.ptp_start_gate_us` (50 µs) on both `ptp4l` and `phc2sys` offsets; `ptp_threshold_us` is only the mid-recording warning. `phc2sys_freq` of 20-30k ppb is normal; don't gate on it. Wait 5-10 min after a reboot.
  - CPU/NPU load (e.g. `hailo.infer_every_n=1`) costs only the sync *client* frames. Re-check `framesync_report.json` / `tools/analyse_framesync.py` (detrended p95 is the accuracy figure) after changing fps, sensor mode, `sync_mode` or hailo model; `tools/framesync_sweep.py` automates sweeps.
