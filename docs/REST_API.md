# Controller REST API (v1)

A resource-oriented HTTP API on the controller for external programs on the
lab LAN — an experiment controller (pyControl, MATLAB, a bespoke acquisition
script) that needs to read system state or start/stop recordings without
driving the Socket.IO web UI.

Implemented as a Flask blueprint in `src/controller/rest_api.py`, mounted at
`/api/v1`. It is a thin layer over the same `ControllerFacade` the web UI's
Socket.IO handlers call, so the two entry points stay in step.

The older `/facade/*` routes (`list_modules`, `module_health`,
`exported_recordings`, `send_command`) are unchanged and still available;
`/facade/send_command` remains the escape hatch for issuing an arbitrary
module command, which `/api/v1` deliberately does not expose.

## Authentication

Every route except the index authenticates with a bearer token:

```
Authorization: Bearer <secret>
```

`<secret>` is **either**:

- the **shared admin password** — the same credential the web UI login uses
  (`sudo cat /etc/saviour/admin_credentials` on the controller); **or**
- a **named API token** minted via `POST /api/v1/tokens` (see
  [API tokens](#api-tokens)). Preferred for a script — it can be revoked on
  its own without disturbing the web UI login.

The `/api/v1/tokens` management routes require the **admin password
specifically** (not an API token), so a leaked scoped token cannot mint more.

The controller serves **plain HTTP** (no TLS) — the token crosses the LAN in
the clear, exactly as the web UI login already does. The project threat
model treats the LAN as the trust boundary (see the top-level `CLAUDE.md`).
Do not expose the controller off-LAN. There is no rate-limiting or lockout
on a bad token, same as the web UI.

## Conventions

| Outcome | Response |
|---|---|
| Success | the resource as bare JSON, `200` (`201` for a created session) |
| Failure | `{"error": {"code": "<slug>", "message": "<text>", ...}}` |

Error statuses: `400` invalid request, `401` bad/missing token, `404`
unknown module or session, `409` conflict (a module already recording, PTP
not synced, a session not in a state that allows the action), `503` the
export share is configured but unreachable.

`base_url` below is `http://<controller>:5000`.

---

**Secrets are masked.** No response or SSE event carries a password: any
`*password*` field (e.g. a module config's `export.share_password`, in
`/modules`, `.../config` and its `config_diffs`) reads `"***"`. A PATCH body
that sends `"***"` back for a password keeps the current one; send a real
value to change it.

## Read endpoints

### `GET /api/v1/` — index

Unauthenticated. Confirms the API is up and lists mounted routes. Discloses
no state. Includes `openapi` (the spec URL) and `docs`.

### `GET /api/v1/openapi.json` — OpenAPI 3.1 spec

Unauthenticated. The hand-maintained `docs/openapi.yaml` rendered to JSON —
point Bruno / Insomnia / a client generator at it.

### `GET /api/v1/readiness?target=all` — start-gate check

One call answering "can a session start on this target right now, and if not
why" — the same checks `POST /sessions` runs, so a script doesn't have to
assemble `/state` + `/modules` + `/ptp` itself and race.

```json
{
  "target": "all",
  "ready": false,
  "checks": {
    "modules_present":        {"ok": true,  "detail": "3 module(s) match 'all'"},
    "modules_online":         {"ok": false, "detail": "offline: camera_d549"},
    "ptp":                    {"ok": true,  "worst_offset_us": 6.2, "gate_us": 50, "detail": null},
    "share":                  {"ok": true,  "status": "ok", "free_pct": 42.0, "detail": null},
    "not_already_recording":  {"ok": true,  "detail": "idle"}
  }
}
```

`ready` is the AND of every check's `ok`. The `share` check reads the
controller's **cached** NAS health (no live mount, so it's safe to poll);
`POST /sessions` still does an authoritative live probe. `share.ok` is false
until the periodic monitor has sampled the share at least once
(`status: "unknown"`).

The body also carries `rig` (the rig check, shape under `/state` below). It is
advisory and **not** part of `ready`: a rig missing expected hardware never
blocks a start. A script that wants to refuse can check `rig.level == "error"`
itself.

### `GET /api/v1/state` — system rollup

```json
{
  "version": "v0.9-271-gd49ae06e",
  "uptime_s": 43201,
  "recording": true,
  "sessions": {"total": 3, "active": 1, "pending": 0, "scheduled": 1,
               "paused": 0, "stopped": 1, "error": 0},
  "modules": {"total": 6, "online": 6, "offline": 0, "behind": 0},
  "ptp": {"worst_offset_ns": 8200, "start_gate_ns": 50000, "synced": true},
  "disk": {"status": "ok", "free_gb": 812.4, "free_pct": 41.3, ...},
  "ui_clients": {"total": 2, "admins": 1, "ips": ["10.0.0.23", "10.0.0.41"]},
  "rig": {
    "level": "error", "ok": false, "pending": false,
    "summary": "Shock/motor controller: 0 of 1 (apa_arduino_2904 offline)",
    "items": [
      {"label": "Shock/motor controller", "types": ["apa_arduino"], "min": 1,
       "severity": "required", "count": 0, "status": "short",
       "present": [], "faulty": [],
       "offline": [{"id": "apa_arduino_2904", "name": "APA rig"}]}
    ],
    "alert_after_s": 600
  }
}
```

`rig` compares the hardware this rig type is expected to have
(`rig.expected` in controller config, edited on the web UI's Settings →
Controller → **Rig** tab) with the modules present. A module counts when it is
online and reports no `hardware_fault`; faulty ones are listed with their
reason and offline ones by name (only modules seen since the controller
started are known, so one that never appeared is only counted). `level`:
`ok`, `pending` (within `rig.startup_grace_s` of a controller start or fleet
update), `warning` (only optional items short) or `error` (a required item
short). Item `status`: `ok` / `pending` / `short` / `faulty`.

`ui_clients` counts web UI browser tabs connected over Socket.IO (each tab is one;
REST callers aren't counted), how many of those are signed in, and their
addresses. Check it before a deploy or a reboot to see whether anyone is
using the UI.

`ptp.synced` is `worst_offset_ns <= start_gate_ns` (the
`recording.ptp_start_gate_us` threshold, ×1000). It is the same condition
the recording-start gate enforces, so a script can check it *before*
starting a session. `worst_offset_ns` is `null` when no PTP data is
available yet — treat that as not synced. `disk` is the controller's last
cached share probe; reading it does not trigger a mount.

### `GET /api/v1/health`

```json
{"summary": { ... get_health_summary() ... },
 "modules": {"camera_a1b2": { ...per-module health... }, ...}}
```

### `GET /api/v1/ptp`

Per-module PTP offsets plus the fleet-worst and the gate verdict:

```json
{
  "worst_offset_ns": 8200,
  "start_gate_ns": 50000,
  "synced": true,
  "modules": {
    "camera_a1b2": {"ptp4l_offset_ns": 8200, "phc2sys_offset_ns": 1100,
                    "ptp4l_freq": -24310}
  }
}
```

### `GET /api/v1/modules` · `GET /api/v1/modules/<id>`

The module registry (`{id: {...}}`), or one module. `404` for an unknown id.

### `GET /api/v1/modules/<id>/health`

One module's health dict. `404` for an unknown id; `{}` if the module is
known but has not reported health yet.

### `GET /api/v1/modules/<id>/config` — read the config shape + sync state

```json
{
  "module_id": "camera_a1b2",
  "config_sync_status": "SYNCED",
  "config_diffs": [],
  "config":        {"camera": {"fps": 30, "sensor_mode_index": 0}, "recording": {...}},
  "target_config": {"camera": {"fps": 30, "sensor_mode_index": 0}, "recording": {...}}
}
```

`config` is the module's **last controller-confirmed** config (updated
whenever the module reports back, including after every `set_config`) — the
shape a `PATCH` body slots into. `config_sync_status` is `SYNCED` /
`PENDING` / `FAILED` / `UNKNOWN`; `config_diffs` lists the mismatching keys
when `FAILED`. `_`-prefixed internal keys are hidden unless
`?include_private=true` (readable, never writable). `404` for an unknown id;
`config` is `{}` if the module has not reported a config yet.

### `PATCH /api/v1/modules/<id>/config` — partial config update

Deep-merges the body onto the module's current config and pushes the merged
result (the same full-config `set_config` the web UI sends). Nested objects
merge key-by-key; scalars and lists replace wholesale. `_`-prefixed keys are
dropped.

```bash
curl -X PATCH "$base_url/api/v1/modules/camera_a1b2/config?wait=8" \
  -H "Authorization: Bearer $PW" -H "Content-Type: application/json" \
  -d '{"camera": {"fps": 90, "sensor_mode_index": 1},
       "recording": {"segment_duration_s": 600}}'
```

Applying is a round-trip to the module, so the default response is **`202`**
with `config_sync_status: "PENDING"` — poll `GET .../config` until `SYNCED`.
`?wait=<secs>` (capped at 30) blocks server-side for the ack and returns
**`200`** once `SYNCED` (still `202` if it stays pending). Response body:

```json
{"module_id": "camera_a1b2", "config_sync_status": "PENDING",
 "config_diffs": [], "applied": {"camera": {"fps": 90}},
 "target_config": { ...full merged config sent to the module... }}
```

- `409` `module_recording` — the module is mid-recording. (Parity with the
  Socket.IO save path. The `/facade/send_command` `set_config` escape hatch
  does **not** enforce this; this route does.)
- `409` `config_unavailable` — the module has not reported a config yet, so
  there is nothing to merge onto. Retry shortly.
- `400` `invalid_request` — empty body, or a non-object body.
- Keys that change the capture pipeline (camera `sensor_mode_index`,
  `width`/`height`, `bitrate_mb`, `sync_mode`, flips, `rotation`) trigger a
  full stop/reconfigure/restart on the module — allow a few seconds and, for
  PTP-affecting changes, minutes for `phc2sys` to reconverge before the
  recording-start gate will pass.

A `readonly` API token gets `403` here (non-GET).

### `POST /api/v1/modules/<id>/pulse` — TTL one-shot pulse

Fires a single timestamped pulse on a **TTL module's** output pin — for
marking a moment during an active recording (a closed-loop stimulus, a
detected-behaviour marker) from the external experiment controller this API
is for, as opposed to the bench-only `test_pin` reachable via the
`/facade/send_command` escape hatch.

```bash
curl -X POST "$base_url/api/v1/modules/ttl_ab12/pulse" \
  -H "Authorization: Bearer $PW" -H "Content-Type: application/json" \
  -d '{"pin": 19, "duration_ms": 20}'
```

The pin must be configured as an output with **no automatic generator**
(`ttl.pins.<pin>.mode: "None"` — a plain output pin, held inactive, added
specifically so `pulse_pin`/`test_pin` can drive it without racing a running
`experiment_clock`/`pseudorandom`/`interval_pulse`/`experiment_start`
generator thread on the same GPIO line). If what you actually want is a
single pulse fired automatically the moment a recording starts — not
triggered by an external API call — that's `mode: "experiment_start"`
(`delay_s`/`pulse_duration_s`), not this endpoint; see `TTLConfigCard` or
`PATCH .../config`.

- `404` unknown module id.
- `400` `wrong_module_type` — the module isn't a `ttl` module.
- `400` `invalid_request` — missing/non-integer `pin`, non-numeric
  `duration_ms`, or a `pin` not present in the module's reported config.
  `duration_ms` defaults to `20`, and is clamped to `2000` (2 s) rather than
  rejected.
- `409` `pin_not_output` — the pin is configured as `mode: "input"`.
- `409` `pin_busy` — the pin is configured with a generator mode; switch it
  to `"None"` first.

**Response is `202`, not the pulse result:**

```json
{"module_id": "ttl_ab12", "pin": 19, "duration_ms": 20.0, "dispatched": true}
```

This dispatches the command and returns immediately — it does **not** wait
for or report the actual onset/offset timestamps. There is no ZMQ
command/ack correlation mechanism yet (every command is a fire-and-forget
ROUTER/DEALER string, see `CLAUDE.md` "No correlation IDs on ZMQ commands"),
so the only authoritative record of exactly when the pulse fired is the
module's own TTL events CSV, written synchronously by the module process
(`pulse_pin`'s `_write_ttl_event` calls happen before it acks the command) —
rows carry a `[api]` suffix on `pin_description` so they're distinguishable
from input edges and generator-driven pulses. Read it back after the
session exports, or via a live `tail` over SSH if you need it sooner.

A `readonly` API token gets `403` here (non-GET).

### `GET /api/v1/sessions` · `GET /api/v1/sessions/<name>`

All recording sessions (`{name: {...}}`) or one, serialised from the
`RecordingSession` dataclass (`state`, `modules`, `start_time`,
`duration_minutes`, `pending_exports`, `plans`, …). `404` for an unknown
name.

Times (`start_time`, `end_time`, `error_time`) are UTC with an explicit `Z`,
compact form `20261120-143000Z`. Sessions recorded before 2026-11-20 carry the
zone-less form `20261120-143000`, which is the controller's local time
(Europe/London: an hour ahead of UTC in summer); `src/shared/timestamps.py`
`parse()` reads both. New session names end in the UTC time of day plus `Z`
(`exp-143000Z`).

### `GET /api/v1/exports`

```json
{"exported_recordings": ["MyExp_.../20260907/camera_a1b2/seg0.mp4", ...],
 "pending_exports": 0, "failed_exports": 0}
```

### `GET /api/v1/events` — Server-Sent Events stream

A `text/event-stream` of typed controller events, so a caller doesn't have to
poll. Event types:

| `type` | payload | fired when |
|---|---|---|
| `sessions` | `{"sessions": {name: {...}}}` | any session state change (full snapshot) |
| `modules` | `{"modules": {id: {...}}}` | the module registry changes (online/offline, discovery) |
| `alert` | `{"key", "title", "message", "severity"}` | any controller fault — module offline, PTP degraded, export stall, low disk, … (independent of whether Teams alerting is configured) |
| `marker` | `{"session", "label", "recv_wall_ns"}` | a marker is accepted |
| `ttl_edge` | `{"module_id", "pin", "state", "mode", "description", "timestamp_ns"}` | a TTL module input pin edge (fires live, before the session's CSV exports — see `pulse_pin`'s note above on why there's no equivalent synchronous signal the other direction) |
| `rfid_read` | `{"module_id", "unit_address", "transponder_id", "transponder_type", "packet_ts", "total_reads"}` | an RFID transponder read (all-zero IDs excluded; with presence tracking on, only when `rfid.presence.record` keeps raw reads). Live and lossy; the durable copy is the RFID module's database sync |
| `rfid_enter` / `rfid_exit` | `{"module_id", "unit_address", "transponder_id", "transponder_type", "enter_ts"}`, plus `exit_ts`, `duration_s`, `ping_count`, `closed_reason` on exit | an RFID presence visit opens / closes (needs `rfid.presence.enabled`) |

Every event also carries `type` and `ts` (controller epoch seconds). Optional
`?types=marker,alert` restricts the stream. Comment lines (`: keep-alive`)
arrive every 15 s.

```python
import requests, json
r = requests.get(f"{BASE}/events?types=sessions,alert",
                 headers=AUTH, stream=True)
for line in r.iter_lines():
    if line.startswith(b"data: "):
        evt = json.loads(line[6:])
        print(evt["type"], evt)
```

Each subscriber holds a worker thread for the life of the connection — keep
the number of concurrent `/events` clients small.

---

## Recording lifecycle

### `POST /api/v1/sessions` — create (and optionally start) a session

Request body:

| field | type | default | notes |
|---|---|---|---|
| `name` | string | — | **required**; formatted into the final session name (target + date appended) unless it already looks complete |
| `target` | string | `"all"` | module id, module type (`"camera"`), or `"all"` |
| `duration_minutes` | number | `null` | `null` = manual stop |
| `researcher` | string | `null` | |
| `unattended` | bool | `false` | long-term posture: self-heal instead of terminal `ERROR` |
| `autostart` | bool | `false` | if true, start recording immediately after creation |
| `allow_mixed_builds` | bool | `false` | create the session even if a target module isn't on the controller's build (see below) |
| `external_sync` | string | `null` | what records alongside SAVIOUR and gets the sync pulses: `"ephys"` (Open Ephys) or `"neurologger"`. Rig items marked `"when": "<kind>"` count (e.g. an Ephys sync TTL module becomes required) and that kind's sync modules' lines, with whether each was confirmed on the acquisition system, are stored as `ephys_wiring`. Unconfirmed or stale sync lines add `rig_warnings` lines starting `Sync — `. An unknown value is `409` `session_rejected`; never refused for a short rig |
| `ephys` | bool | `false` | older form of `external_sync: "ephys"`; the session records ephys (Open Ephys or a logger) alongside SAVIOUR: rig items marked `"when": "ephys"` count (an Ephys sync TTL module becomes required) and the sync modules' lines, with whether each was confirmed on the acquisition system, are stored as `ephys_wiring`. Unconfirmed or stale sync lines add `rig_warnings` lines starting `Sync — `. Never refuses the session |
| `protocol` | string | `null` | name of a protocol in the controller's protocol library (designed in the web UI). The session keeps a copy and each TTL module in the target runs it on its Scheduled pins, timed from the recording start. Refused (`409`) if the name is unknown, no TTL module is in the target, or a module's Scheduled pins can't run it |

Preflight: the export share is checked for free space first — `503`
`share_unavailable` if it is configured but unreachable or full. Then every
target module must run the controller's build (module version sync: the
controller updates modules on another build by itself, between recordings):
one that is still updating, failed to update, is pinned (`update.pinned`) or
needs Python packages is `409` `modules_behind`, naming them, unless
`allow_mixed_builds` is true.

`201` on success with the created session object. If `autostart` was
requested but the start gate rejected it (e.g. PTP not yet converged), the
session is still created `PENDING` and the body carries an
`"autostart_error"` field — retry with `POST .../<name>/stop` +
recreate, or wait and call the start path via the web UI. A facade
rejection (no online modules, name clash, modules already recording, a
protocol that won't run) is `409` `session_rejected`. The session object
carries `protocol` (the copy, or `null`), `rig_check` (the rig check when it was
created) and `rig_warnings`: one line per expected item that was short or
faulty (e.g. `"Required — Shock/motor controller: 0 of 1"`). A short rig
never refuses the session. Rig items may carry `application` (a TTL item
that counts only modules with that `ttl.application`, e.g. `ephys_sync`) and
`when` (`"ephys"` / `"neurologger"`: counts only for sessions with that `external_sync`); in `GET /api/v1/state`
such an item has `"active": false` and doesn't affect `level`.

```bash
curl -X POST "$base_url/api/v1/sessions" \
  -H "Authorization: Bearer $PW" -H "Content-Type: application/json" \
  -d '{"name": "loom_batch7", "target": "all", "autostart": true}'
```

### `POST /api/v1/sessions/<name>/stop`

Sends `stop_recording` to the session's modules. `200` with the session
object (it stays `ACTIVE` until every module confirms, then flips to
`STOPPED`). `404` for an unknown name.

### `POST /api/v1/sessions/<name>/pause` · `.../resume`

Habitat Sessions only (sessions with per-plan strategies). `409`
`pause_rejected` / `resume_rejected` for a plain session or one not in the
right state.

### `POST /api/v1/sessions/<name>/marker` — drop an event marker

Appends a labelled row to `<session>/markers.csv` on the share, stamped with
the controller's wall clock (it is the PTP grandmaster, so the same timebase
as module frame timestamps). This is how an external experiment controller
gets its behavioural events — trial start, stimulus onset, reward, poke —
into the recording timeline.

| body field | type | | |
|---|---|---|---|
| `label` | string | **required** | the event name |
| `source` | string | optional | e.g. `"pyControl"` |
| `t` | number | optional | the caller's own epoch time for the event, in **seconds** (as from `time.time()`) |

Only valid while the session is `ACTIVE` — `409` `marker_rejected` otherwise,
`404` for an unknown name. `201` on success with
`{recv_wall_ns, recv_iso, label}`. `recv_wall_ns` is the controller's receive
time (good to ~1 ms on the LAN); `markers.csv` columns are
`recv_wall_ns, recv_iso, label, source, client_wall_ns`.

```bash
curl -X POST "$base_url/api/v1/sessions/$S/marker" \
  -H "Authorization: Bearer $PW" -H "Content-Type: application/json" \
  -d '{"label": "trial_1", "source": "pyControl", "t": 1757246400.512}'
```

### `GET /api/v1/sessions/<name>/markers` — read the markers back

Returns `{"count": N, "markers": [...]}` — the parsed `markers.csv` rows
(`recv_wall_ns` as an int, `client_wall_ns` int-or-null). `?since=<epoch
seconds>` keeps markers at/after that time; `?limit=<N>` keeps the most
recent N. Useful for a post-blip "did my last markers land?" check and for a
monitoring view that doesn't want share access. `404` for an unknown name.

### `DELETE /api/v1/sessions/<name>`

Query params: `files` (`true`/`false`, default `true`) — also delete the
session's files from the share; `force` (`true`/`false`, default `false`) —
delete even with unresolved/failed exports.

`200` `{"deleted": true, "session_name": "..."}`. `404` for an unknown
name. `409` for an active/scheduled session (stop it first) or unresolved
exports without `force` — the latter carries `export_warning`,
`pending_exports`, `total_exports_failed` and `export_failed_modules` in the
error body. Only `pending_exports > 0` or a non-empty `export_failed_modules`
(modules whose export failed permanently and hasn't since succeeded, e.g. via
"retry failed exports") blocks; `total_exports_failed` is a lifetime count,
informational only.

---

## A/V sync test rig

A piezo buzzer + LED on a **microphone module's** GPIO, used to measure how
well audio lines up with video. Wiring, config (`sync_pulse.*`) and how to
read the results: [`docs/AV_SYNC_TEST.md`](AV_SYNC_TEST.md).

### `POST /api/v1/modules/<id>/sync_selftest`

Buzz-to-audio delay self-test on a microphone module (no session). Body, all
optional: `{"pulses": 10, "interval_s": 1.2, "pulse_ms": 50, "calibrate":
true}`. Returns `202` immediately; the module records to a scratch folder for
~`4 + pulses x interval_s` seconds. A clean run (most pulses found, loud,
tight) stores each AudioMoth's audio anchor offset, which later recordings
use; `"calibrate": false` only measures. `"mic_input"`: `"internal"`
(default) moves any AudioMoth on an external mic to its internal one for the
test and back after; `"current"` leaves each on its active mic, to compare
the inputs. Only internal-mic results are stored as calibration (external
ones carry `calibration_skipped`). `"external_distance_m"` (0-100) is the
buzzer-to-mic distance whose flight time is removed for units on the
external mic, in place of `sync_pulse.mic_distance_m`. `400` `wrong_module_type` if not a
microphone, `404` unknown module. The module refuses (logged) while
recording or with no `sync_pulse.buzzer_pin` configured.

### `GET /api/v1/modules/<id>/sync_selftest`

The latest result (controller memory only): per AudioMoth `mean_ms` /
`median_ms` / `std_ms` / min / max of *audio onset − GPIO edge*, each
pulse's offset and SNR, plus the clock-fit quality, the `anchor` used, the
`latency_offset_ms` in force and the `measured_offset_ms` (or
`calibration_skipped` with the reason); `calibrated` lists the offsets
stored. Positive = audio placed late. `404` `no_result` before the first run. Also published on `/events`
as `sync_selftest_result`.

### `POST /api/v1/sessions/<name>/sync_pulses`

Fire buzzer/LED pulses on the session's microphone module(s) while it
records; each edge goes to a `*_sync_pulses_*.csv` that exports with the
session for `tools/av_sync_check.py`. Body, all optional: `{"count": 10,
"interval_s": 2, "pulse_ms": 50, "module_id": "..."}` (`interval_s` is at
least 1). `202` with the targeted `modules`; `409` `session_not_active` or
`no_target` (no microphone module in the session); `404` unknown session.

---

## Controller self-update

### `GET /api/v1/system/update`

Whether the controller can `git pull`:

```json
{"available": true, "branch": "staging", "remote": "git@github.com:org/saviour.git"}
```

`{"available": false, "reason": "..."}` when `/usr/local/src/saviour` isn't a
git checkout, is on a detached HEAD, or has no `origin` remote (a device that
only ever took ZIP updates). This is the precondition for the `POST`.

### `POST /api/v1/system/update` — `git pull` + rebuild + restart

Runs the same flow as the web UI's "Git Pull": `git fetch --prune origin
<current branch>` → `git reset --hard origin/<branch>` → stage the tree as the
module update package → optionally rebuild+restart the controller and/or tell
every module to pull.

**Requires the admin password** (not a scoped API token) — it deploys code
fleet-wide. Only ever pulls the checkout's own already-configured
origin/branch; there is no way to pass a URL or ref. The controller is
snapshotted first (revertible from the web UI's update page).

| body field | type | default | |
|---|---|---|---|
| `apply_controller` | bool | `true` | `pip install --no-index` + `npm run build` + `systemctl restart saviour.service` |
| `deploy_modules` | bool | `false` | send `update_saviour` to every module first (each fetches `GET /update/package`, rsyncs, restarts). With module version sync on (`updates.sync_modules`, default) modules follow the new build within a minute anyway, one or two at a time and never mid-recording; this only makes it immediate and all at once |

```bash
curl -X POST "$base_url/api/v1/system/update" \
  -H "Authorization: Bearer $PW" -H "Content-Type: application/json" \
  -d '{"apply_controller": true, "deploy_modules": true}'
```

Response:

```json
{"branch": "staging", "old_commit": "34a1ab8", "new_commit": "313a302",
 "modules_notified": 4, "applying": true}
```

`202` when `apply_controller` is true (a restart is imminent — **the
connection drops mid-response**). To confirm it landed, note `uptime_s` from
`GET /api/v1/state` before the call, then poll it until `uptime_s` is lower
(the controller restarted) and `modules.online` equals `modules.total`. Don't
poll `version`: it is written one commit behind and a merge often leaves it
unchanged. `tools/deploy_staging.sh` does this check and wait for you. `200`
when it's false (staged only, no restart). `409`
`update_unavailable` if there's no usable git checkout. `500` `git_failed`
(message carries git's stderr) on a fetch/reset error — the pre-update
snapshot still exists.

The git reset is **hard** (not a merge) by design: a device that has ever
taken a ZIP update has a working tree git never checked out, which a merge
would spuriously conflict against. A hard reset always lands exactly on
`origin/<branch>`.

---

## API tokens

Named bearer tokens as an alternative to embedding the web-UI admin password
in a script. Stored on the controller as SHA-256 hashes in
`/etc/saviour/api_tokens.json` (mode 600) — the raw token is shown once, at
creation, and is not recoverable afterwards. These routes require the
**admin password** (not an API token).

### `GET /api/v1/tokens`

`{"tokens": [{"name": "pyControl-rig3", "created": "2026-09-07T..."}]}` —
metadata only, never the hash.

### `POST /api/v1/tokens`

Body `{"name": "pyControl-rig3", "readonly": false}`. `201`
`{"name", "token", "created", "readonly"}` — **record `token` now**. `409` if
the name is taken, `400` if empty.

A `readonly: true` token may call **GET routes only** (including
`/events`) — any `POST`/`DELETE` with it returns `403` `forbidden`. Use one
for a monitoring or dashboard script so a bug can't stop a recording.

### `DELETE /api/v1/tokens/<name>`

`200` `{"revoked": true, "name": "..."}`; `404` for an unknown name. The
token stops authenticating immediately.

```bash
PW=$(ssh controller sudo cat /etc/saviour/admin_credentials)
curl -X POST "$base_url/api/v1/tokens" \
  -H "Authorization: Bearer $PW" -H "Content-Type: application/json" \
  -d '{"name": "pyControl-rig3"}'
# -> {"name":"pyControl-rig3","token":"XZ...","created":"..."}
```

---

## pyControl integration sketch

From a pyControl *host* task-definition file (plain Python), gate the
experiment on rig readiness, then bracket it with start/stop:

```python
import time
import requests

BASE = "http://192.168.0.98:5000/api/v1"
AUTH = {"Authorization": "Bearer " + open("/etc/saviour_token").read().strip()}

def saviour_start(name):
    st = requests.get(f"{BASE}/state", headers=AUTH, timeout=5).json()
    if not st["ptp"]["synced"]:
        raise RuntimeError(f"PTP not synced: {st['ptp']['worst_offset_ns']} ns")
    r = requests.post(f"{BASE}/sessions", headers=AUTH, timeout=10,
                      json={"name": name, "target": "all", "autostart": True})
    r.raise_for_status()
    body = r.json()
    if body.get("autostart_error"):
        raise RuntimeError(body["autostart_error"])
    return body["session_name"]

def saviour_mark(session_name, label):
    requests.post(f"{BASE}/sessions/{session_name}/marker",
                  headers=AUTH, timeout=5,
                  json={"label": label, "source": "pyControl",
                        "t": time.time()}).raise_for_status()

def saviour_stop(session_name):
    requests.post(f"{BASE}/sessions/{session_name}/stop",
                  headers=AUTH, timeout=10).raise_for_status()
```

Call `saviour_mark(s, "trial_1")` (etc.) from the task's event handlers so the
behavioural timeline lands in `markers.csv` alongside the video/audio. For a
watchdog, tail `GET /events?types=alert,sessions` on a background thread and
abort the run if a module drops.

## Not yet in the API

Arbitrary module commands (`/facade/send_command` still covers this),
scheduled-session and Habitat-session *creation*, controller-config
reads/writes, bulk config apply across a target (`apply_section_to_type`),
per-module reboot/update and revert of a controller self-update, a
per-session file manifest + bearer-minted download token, token `last_used`
timestamps. Candidates for a later version; the blueprint is the place to add
them. (Controller `git pull` self-update **is** now here — see *Controller
self-update* above.)
