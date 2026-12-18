# Module version sync: the controller's build is the fleet's build

Status: built 2026-12-16 (steps 1-4 except `protocol_version`). Step 5 on
the desk fleet: after the deploy that brought it in and after a
controller-only deploy (`SYNC_ONLY=1`), all four modules converged by
themselves, two at a time (~3 min). An update deferred by a recording
seen on hardware 2026-12-16 (the recording TTL updated only after its stop).

**Built as:** `src/shared/build_id.py` (build = hash of `src/` minus the
frontend, `scripts/`, `tools/`, `hailo_models/` and the top-level install
scripts; local clutter and frontend-only changes don't count), stamped by
`stage_zip` into the package as `.saviour_build` and into `update_meta.json`
(`build`, `package_sha256`). Modules report `build`, `build_pinned`
(`update.pinned`) and `missing_packages` in every heartbeat. The controller's
`module_build_sync.py` (pure; on `Modules`) keeps each module's
`build_state` (`current` / `updating` / `behind` / `pinned` /
`needs_packages` / `unknown`), serialised with every module. `web.py`'s
sync thread restages at startup when the controller's own build differs
from the staged one (an uploaded package not yet installed is left alone
for an hour), then every 20 s sends `update_saviour` with `force: false`
to modules that are behind, online and not recording, at most 2 at once,
retries 2 min apart ×3 then hourly, an update that brings no new build in
6 min counts as failed. `updates.sync_modules` (controller) turns it off.
Rig check: behind / pinned / needs_packages = faulty with the reason;
`/api/v1/state` `modules.behind`; `POST /api/v1/sessions` refuses with
`409 modules_behind` unless `allow_mixed_builds`; session metadata carries
`software_build` and each module's `build` / `build_state`; System page
badge (OLD BUILD / UPDATING / PINNED / NEEDS PACKAGES) and the module list
version coloured. The web UI's own session start relies on the rig check's
confirmation (only for modules in the rig profile). Not built:
`protocol_version`; a web-UI start gate beyond the rig check.

## Why

Modules are updated only when someone deploys, and only the modules that are
online then and manage to apply the update. Nothing compares versions
afterwards. On 2026-12-13 `ttl_888a` was found on v0.9 (October): every
update since had failed on its 496 MB `/tmp` RAM disk ("No space left on
device", fixed in `41c54525`), and the only sign was its version string in
`/api/v1/modules`. A module that's offline during a deploy, a re-imaged Pi
or a failed update all leave the rig on two builds the same way.

There's no production reason for divergent versions: every mismatch is a
controller/module pairing nobody tested. So the controller's build becomes
the one the whole rig runs, and the controller makes it so.

## Design

**1. Compare builds by package hash, not version string.** `__version__` is
written one commit behind (`git describe` in the pre-commit hook) and often
doesn't change on a merge, so it can't decide anything. `stage_zip` already
writes `update_meta.json`; add `package_sha256` (hash of the zip) and
`tree_hash` (hash of the sorted `path + file sha256` list, so a rebuild of
the same tree matches). A module records the `tree_hash` of the package it
installed (next to `update_manifest`'s manifest) and reports it in `hello`,
heartbeats and `get_config` as `build`. The version string stays, for
people.

**2. The controller brings modules into line.** A module is *behind* when
its `build` differs from the staged package's `tree_hash`. The controller
sends `update_saviour` to a behind module:
- when it registers (hello / back online),
- after every controller update (today's `deploy_modules`, now the default),
- from a check every 10 min, for anything missed.

Per module: at most 3 attempts per build, 2 min apart, then hourly; a new
build resets the count. Updating takes the Pi-wide lock it takes today
(a dual_camera Pi updates once for both processes).

**3. Never mid-recording.** A recording module isn't updated; it's queued
and updated on `recording_stopped` (the frame-sync reconcile already defers
this way). The module's own refusal while recording stays as the backstop.

**4. Visible, and a gate on sessions.** Each module gets a `build_state`:
`current`, `updating`, `behind` (with the last failure, e.g. "No space left
on device"), `pinned`, or `needs_packages` (below). It shows:
- on the System page module rows and the rig check (`rig_check.py`: a
  behind module is *faulty*, so the banner, session-start confirmation and
  daily alert cover it);
- in `GET /api/v1/modules` and `/api/v1/state` (`modules.behind`);
- at session start: a behind or updating module asks for confirmation (UI)
  or returns `409` `modules_behind` (REST) unless `allow_mixed_builds: true`.
  Session metadata already records each module's version; add `build`.

**5. Rollback follows.** Reverting the controller (web UI revert or a
deploy of an older commit) restages the package; modules converge back the
same way.

## Edge cases

- **Unattended rigs (habitat).** Modules that record nearly all the time
  only update between sessions, so a habitat can run behind for a while.
  That's acceptable while controller and modules stay compatible across one
  build step. If a change breaks that, the controller should refuse new
  sessions until modules have converged, not mix builds. Add a
  `protocol_version` integer (bumped only on a breaking controller/module
  change) so the controller can tell "behind but compatible" from "behind
  and incompatible".
- **New Python dependencies.** Modules have no internet, so an update that
  needs a new package can't complete on the module (`missing_dependencies`
  today only logs a warning). The module reports the missing packages;
  the state is `needs_packages`, shown with the `pip install` line, and counts
  as behind for the session gate. Shipping wheels in the package is a
  separate decision (backlog: offline install).
- **Developer pinning.** The one real case for divergence is trying a fix
  on one Pi. A per-module `update.pinned` flag (set on the module, shown on
  every view as a warning) skips automatic updates. A session with a
  pinned module records it.
- **A module that can't update at all** (disk full, broken install) stays
  `behind` with its last error after the attempts run out; the daily rig
  alert repeats it until someone fixes it or removes the module.
- **Update storms.** A whole rig coming back at once (power cut) would
  fetch the package together: serve at most 2 downloads at a time and queue
  the rest (the export queue does the same for exports).

## Build steps

1. `stage_zip`: `tree_hash` + `package_sha256` in `update_meta.json`.
   Module: store the installed `tree_hash`, report `build`. Tests.
2. Controller: `build_state` per module; converge on register, after an
   update and on a 10-minute check; recording deferral; retry/backoff;
   download concurrency limit. Tests with fake modules.
3. Surfaces: System page, rig check, REST fields, session gate
   (`409 modules_behind`, `allow_mixed_builds`), session metadata `build`.
4. `update.pinned`, `needs_packages`, `protocol_version`.
5. Rig check: deploy with one module powered off, power it on, check it
   converges without a deploy; fill a module's `/tmp`, deploy, check the
   failure shows with its reason; start a recording, deploy, check the
   update waits for the stop.

## Not in this plan

- Signed packages (deferred by the threat model).
- Modules fetching from anywhere but their controller.
- Different builds per module type (one package serves every type today).
