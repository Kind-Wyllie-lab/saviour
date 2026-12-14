# Post-process pipelines: jobs that run as a session's files arrive

Status: proposed 2026-12-14, nothing built. Needs phase 2 of
`plans/post-process-page-layout.md` (one job shape) first.

## Why

Post-processing is manual: after a session someone opens Post-Process and
starts a job. For 24/7 experiments (habitat: 16 boxes, several cameras each,
sessions running for days) that means results arrive days late and a broken
camera is found at the end of the session rather than within the hour.
Every module already exports its files at each segment rollover (hourly),
so the controller knows when each hour of data is complete.

## The idea

A **pipeline** is a list of steps attached to a session (copied into it at
start, like a protocol) or set as the rig default. Each step is a job type
with its parameters, **when** it runs and **where**:

```
Pipeline "habitat hourly"
  File by box        each segment   controller
  Data check         each segment   controller
  USV detection      each segment   worker: habitat-server
  Box mosaic         each day       worker: habitat-server
  NWB export         session end    controller
```

Every run shows in the Post-Process Jobs list like a manual job, tagged with
the pipeline step that started it.

## Triggers: on data, not the clock

A step runs when its data is complete, not on a timer: an hourly timer
doesn't know whether the files are there yet (an export takes 2-90 s, and a
failed or late one would leave the job half the data).

- **each segment** -- when every module the step covers has exported
  segment N (`export_complete` per module; a dual_camera Pi counts once per
  camera). Scoped by **group**: with `scope: group`, box B01's run for
  segment N starts when B01's modules are in, without waiting for other
  boxes. A module that's offline or in a gap past a timeout (default 15 min)
  doesn't hold the run: it runs on what arrived and records what's missing.
- **each day** -- when the UTC day's last segment is complete (the same
  settle rule `framesync_check.day_is_complete` uses).
- **session end** -- after the session's final export.
- **manual** -- the step's Run button (with "all segments so far").

Late data (a recovered export after the run) marks that run **stale**, and it
is rerun once the data is complete.

## Where steps run

- **Controller**, for light steps: file by box (hard links), data checks,
  hashing, index files. Run at low priority (`nice 10`, `ionice -c3`), one
  at a time, so they never compete with the controller's real jobs: PTP
  grandmaster, receiving exports, the web UI. A step type declares its
  cost; heavy types (compose, USV detection, tracking) can't be set to run
  on the controller of a rig with more than N cameras.
- **External worker**, for everything heavy (the habitat server, a GPU
  workstation, a cluster gateway). **The worker pulls; the controller
  doesn't push**:
  - `POST /api/v1/pipeline/claim {worker, types}` returns the next queued
    run of a type the worker handles (session, segment, group, step
    parameters and the files as share-relative paths), or `204`.
  - The worker reads the files from the share (or the NAS the share is
    exported to) and writes results into the session under
    `derived/<step>/...`.
  - `POST /api/v1/pipeline/runs/<id>` reports progress, completion or
    failure (with a message); a claim not reported on for 10 min goes back
    to the queue.
  
  Pull keeps a busy or offline worker harmless (runs wait), needs no
  inbound ports or credentials on the worker, and lets several workers
  share the queue. A reference worker (`tools/saviour_worker.py`) wraps any
  command: it substitutes the run's paths into a command line from its own
  config, so a lab can plug in DeepLabCut, a MATLAB script or a cluster
  submit.
- **Worker token.** Workers must not hold the admin password (today's only
  REST credential). Add scoped tokens (claim and report only), issued on the
  controller config page; ties into `plans/remote-access-auth-hardening.md`.

## Notifications (webhooks)

Optional, separate from doing the work: the controller POSTs a short JSON
event (`segment_exported`, `session_ended`, `run_done`, `run_failed`) to
configured URLs, for Slack / ntfy / a lab's own automation. Best effort,
three retries, never blocks anything.

## Guards

- **Backlog is visible, never silent.** The Jobs list and the System page
  show each step's lag ("USV detection: 3 h behind, 14 runs queued"). Past a
  limit (default 24 runs) the step pauses with an alert rather than queueing
  without end.
- **Idempotent, per segment.** Each run writes under its own segment key, so
  a controller restart, a rerun or a second worker never duplicates or skips
  work; a run's record (who, when, version, parameters, inputs' sizes) is
  kept with its output.
- **Never on files still arriving.** Only complete, exported segments; a
  running segment is never touched.
- **Storage.** A step declares roughly how much it writes; the controller
  refuses a pipeline that would fill the share (same preflight sessions use).
- **Deleting a session** removes its queued runs; a worker reporting on a
  deleted session is told to drop it.

## Step types (first ones)

| Type | When | Where | Notes |
|---|---|---|---|
| File by box | each segment | controller | `tools/session_by_group.py`, made incremental (add one segment's links) |
| Data check | each segment | controller | dropped frames, gaps, clip %, file vs CSV counts per segment; alerts within the hour |
| File hashes | each segment | controller | `plans/recording-file-hashing.md` |
| USV detection | each segment | worker | `tools/usv_detect.py` per AudioMoth |
| APA / pose tracking | each segment | worker | `tools/apa_track.py`, LP |
| Box mosaic / time-lapse | each day | worker | `plans/habitat-post-processing.md` |
| NWB export | session end | controller or worker | existing converter |

## UI

- Post-Process: a **Pipeline** tile in the New job modal: the session's
  pipeline (steps, when, where, state, lag) with Pause / Resume / Run now
  per step, and per-step runs in the Jobs list.
- New Session form: pick a pipeline from a small library (like protocols);
  the rig's default preselected.
- Controller config: workers (name, token, last seen, types it handles)
  and webhook URLs.

## Build steps

1. Job runner (post-process plan phase 2), plus `File by box` and `Data
   check` as job types.
2. Pipelines: library, session copy, triggers (segment / day / session end,
   group scope, timeout, stale reruns), controller target with priority and
   backlog limits. Tests driven by fake export events.
3. External workers: claim/report API, scoped tokens, reference worker,
   requeue on silence. Test with a worker on this desk controller and one
   on the habitat server.
4. Webhooks.
5. Habitat trial: the 3-box pipeline (file by box, data check, USV on the
   habitat server) running for a week; check lag stays under an hour and
   nothing is processed twice or missed.

## Not in this plan

- Real-time triggers during recording (`plans/event-triggers.md`): those
  act on hardware within milliseconds; pipelines work on files afterwards.
  They might share a rule editor later.
- Running arbitrary code on the controller from the UI: controller steps
  are built-in types only; anything custom runs on a worker.
