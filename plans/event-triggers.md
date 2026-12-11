# Event triggers: modules advertise triggers, rules map them to actions (v0.13)

Status: proposed 2026-12-11, nothing built. This is phase 3 of
`plans/session-protocol.md` ("event rules"), worked out for the two real
cases we have, APA shocking and the Loom stimulus. It replaces their one-off
trigger code with one model instead of adding a third.

## The idea

Modules already advertise (or will, via the capability manifest) the
**actions** a protocol can run: `ttl.pulse`, `sound.play`,
`apa_arduino.shock`. They should also advertise the **triggers** they can
fire: `apa_camera.zone(name)`, `loom_camera.zone(name)`, `ttl.edge(pin)`,
`rfid.read(antenna)`. A protocol then holds **rules** as well as timed steps:
"when the rat enters zone A, play sound B" or "while the rat is in the shock
zone, shock".

What exists today, which this would replace:

| Rig | Trigger | Action | Where it runs | Code |
|---|---|---|---|---|
| APA | rat in shock zone ≥ 0.5 s, until it leaves | shock grid on (lease refreshed) | controller | `variants/apa/shock_automation.py` |
| Loom | rat crosses the zone line (debounced) | looming stimulus start/stop | the camera Pi itself, in the frame callback | `loom_camera_module.py` (`_stimulus_armed`) |

## Where I'd push back on the simple version

**1. Zone entry is a state, not just an event.** APA doesn't shock *on*
entry: it waits 0.5 s in the zone, then holds the shock *while* the rat stays,
and stops if zone reports go stale (camera crashed, tracking lost). "On enter
→ do X" can't express that, and the stale-report failsafe is the part that
matters most. So two rule kinds:

- **On event → instant action**: "on enter zone A, play sound B" (with a
  refractory period and a max count).
- **While state → span action**: "while in zone A (after a dwell of N s),
  hold the shock / show the stimulus", ending on exit **or** when the state
  hasn't been reported for `stale_s`. The span's end is guaranteed by the
  rule runner, not by the trigger arriving.

A trigger therefore advertises its kind: `zone` is a state (in/out, reported
on change and as a heartbeat at ~5 Hz); `ttl.edge` and `rfid.read` are events.

**2. Not everything can go through the controller.** The Loom stimulus fires
in the camera's frame callback, a frame after the crossing. Routing it camera
→ controller → module would add ms to tens of ms and a network dependency
mid-trial. That's fine for a shock that waits 0.5 s anyway, not for a visual
stimulus whose latency is the measurement. So rules run in one of two places,
chosen automatically:

- **Local**: trigger and action on the same module (Loom: camera + its own
  stimulus screen) → the rule runs inside the module, no network.
- **Routed**: trigger and action on different modules (APA: camera →
  arduino; "enter zone → sound") → the controller runs it, as APA does now.

The editor shows which, with the expected latency. Faster closed-loop work
than routing allows stays with pyControl (`external_host`,
`plans/pycontrol-live-event-bridge.md`). Direct module-to-module routing is
possible later if routed latency turns out too high; not in the first cut.

**3. Rules need to be on only for part of a session.** APA has habituation /
acquisition / extinction; Loom habituates with the stimulus disarmed. Without
a way to say "only during this block" people will ask for variables and state
machines. So a rule is **enabled during a span** of the protocol timeline
(whole session by default, or a named block of timed steps). That keeps the
rule language at: trigger + filter, action, dwell, refractory, max count,
enabled span. No variables, no state machines (as decided for phase 3).

**4. Zones should be one shared thing.** Loom's zone is a vertical line with
a direction, APA's is its own shape. A tracking camera (apa_camera,
loom_camera, later hailo_camera with a pose model) should own a list of
**named polygon zones in sensor pixels** (the same coordinates as the camera
view model, so they survive crop/scale changes) and the tracked point it
tests. The trigger is then `camera.zone(name)` for any tracking camera. Loom's
line becomes a half-plane polygon on migration.

**5. Safety stays inside the action, not the rule** (decided for protocols
2026-11-16). A rule can call `shock` but the APA armed/disarmed state,
mode (manual/auto/dry_run), per-minute and per-session caps still apply
inside the action, whoever calls it. **Dry run** generalises: every rule can
be set to log what it would have done without doing it, which is how APA's
`dry_run` works today and how a new rule should be checked on a rig first.

**6. Why build it: adoption, not these two rigs** (decided 2026-12-11). The
case isn't APA and Loom, which work; it's that SAVIOUR already gives
centralised protocols across distributed hardware, and experimental logic
on top of that is what would make it usable by labs whose rigs we've never
seen. That changes what the first cut must get right:

- **A third-party module can add triggers and actions without touching the
  controller or the frontend.** `@trigger` / `@action` in the template
  module, a versioned manifest schema, and a module author's guide in
  `docs/readthedocs/`. The editor builds everything from the manifest.
- **Protocols are portable files.** A rule names a module *role* (e.g.
  "tracking camera", "shocker"), bound to real modules when the protocol is
  picked for a session, so a protocol can be shared between labs and rigs.
  (Role targets are already an open item in `session-protocol.md`.)
- **More complex logic, without a general state machine.** The common
  step past single rules is "after 10 entries, or 5 min in block A, move to
  block B" (criterion-based training, reversal). So blocks become the
  states: a rule's action can be `next_block` / `go_to_block`, and blocks
  can end on a time or a count. That covers acquisition → extinction,
  reversal and staircase-like designs, and stays drawable on the Gantt.
  Variables and arbitrary code stay out; pyControl (or an exported
  protocol run by it) is the answer beyond that.
- **Mistakes are cheap to find before an animal is involved**: dry run per
  rule, a simulated trigger source in the designer (`dev:mock` tracked rat,
  manual "fire trigger" buttons), and validation against the manifest.

APA is still migrated first, side by side in dry run until the two logs
agree, so the general version is proven against a validated one before the
old code goes.

## Model

Trigger advertised in the module's capabilities message:

```json
{"trigger": "zone", "kind": "state", "params": {"zone": {"enum_from": "zones"}},
 "fields": ["cx", "cy", "conf"], "heartbeat_hz": 5}
```

Rule in the protocol:

```json
{"rule": "shock in zone", "when": {"module": "apa_camera_1", "trigger": "zone",
  "params": {"zone": "shock"}, "state": "in", "dwell_s": 0.5, "stale_s": 0.5},
 "do": {"module": "apa_arduino_1", "action": "shock", "kind": "span"},
 "enabled": {"block": "acquisition"}, "max_per_min": 20, "dry_run": false}
```

```json
{"rule": "tone on entry", "when": {"module": "loom_camera_1", "trigger": "zone",
  "params": {"zone": "A"}, "edge": "enter"},
 "do": {"module": "sound_1", "action": "play", "params": {"file": "B.wav"}},
 "refractory_s": 10, "max_count": 20}
```

Validated with the rest of the protocol (`src/shared/session_protocol.py`
and its JS twin): modules bound to the session, trigger and action exist in
the manifest, span actions only from state rules, parameters in range.

## Triggered recording (e.g. beam break → high-speed camera clip)

"When the TTL module reads a beam break, the high-speed camera records X
seconds." This is the case where routing latency matters most, and it
touches the v1.0 "no silent data loss" bar, so it gets its own design.

**Don't start the camera on the trigger; cut a clip from a buffer.**
Starting a camera's recording from idle takes far longer than the event
(configure, encoder start: hundreds of ms), and a routed rule adds ms to tens
of ms on top. Instead, while the session runs the camera is **armed**: it
captures and encodes continuously into a ring buffer (picamera2
`CircularOutput`, as `habitat_camera`'s motion clips already do with
`habitat_motion.pre_roll_secs`). The action is
`camera.record_clip(pre_s, post_s)`; the camera writes the buffered `pre_s`
plus the next `post_s` to a clip file. Consequences:

- **Anchor the clip on the trigger's own timestamp, not on arrival.** The
  TTL edge carries its PTP time; the clip covers `[t_edge - pre_s,
  t_edge + post_s]` on the camera's PTP-stamped frames. Routing latency then
  doesn't move the clip at all, it only has to be shorter than the buffer.
  A trigger that arrives after its `pre_s` has left the buffer is logged as
  late, with the frames it lost, and still records what it can.
- **Buffer memory is the limit for high speed.** An encoded ring buffer is
  cheap (a few MB/s at H.264 rates); raw frames are not (a 1440x1080 mono
  camera at 200 fps is ~300 MB/s). The camera advertises `max_pre_s` in its
  manifest from its mode and encoder, and validation refuses a rule asking
  for more. Cameras without a hardware encoder at that rate (Basler at
  high fps) need their own buffering; that's per camera type, behind the
  same action.
- **Overlapping triggers extend the clip** rather than starting a second
  file (a rat breaking the beam repeatedly gives one clip covering all of
  it), up to `max_clip_s`, after which a new clip starts. Each trigger's
  time is still logged, so the analysis knows which events the clip holds.
- **Clips belong to the session they were triggered in**, including one
  still recording when the session stops (it finishes and exports with that
  session). Today a habitat clip mid-trigger at session start exports with
  the *next* session; fix that once, in the shared clip code.

**Liveness changes meaning.** An armed camera isn't recording a session file,
so "not recording" can't be the fault signal (session-protocol phase 4,
recording spans). For a triggered camera the checks are: the buffer is
filling (frames arriving at the set fps), and every trigger produced a clip
(trigger time in, clip file out, within `post_s` + a margin). A trigger with
no clip is a recorded fault, like a gap, never silent.

**Storage caps.** A noisy beam can fire all night. The rule's `max_count` /
`max_per_min` apply, plus a per-session clip storage cap on the camera
(refused triggers are logged, not dropped silently).

**When latency must be near zero: wire it.** A camera with a hardware
trigger input (Basler; a GPIO-triggered sensor) can take the beam signal
directly or through a TTL output, and the rule then only marks and names
the clip. The rule editor offers this when both ends support it; not in the
first cut.

**Phase placement**: needs routed rules (phase 2) and recording spans
(`session-protocol.md` phase 4). Build after the APA migration, with
`habitat_camera`'s motion clips moved onto the same clip code as the first
user, so there's one buffered-clip implementation for every camera type.

## Logging

Every rule decision (fired, suppressed by refractory/cap/disarmed/dry run,
ended by exit or staleness) goes to `<session>_rule_decisions.csv`, with the
trigger's own timestamp, the decision time and, for routed rules, the
action's acknowledged time, so latency is measured on every trial, not
assumed. APA's `_shock_decisions.csv` becomes this file (same columns kept
for one release). The session timeline draws rule rows from it.

## Phases

1. **Triggers in the manifest + shared zones.** `@trigger` beside `@action`;
   named polygon zones on tracking cameras with an editor on the camera card
   (drawn on the snapshot); APA and Loom report `zone` state through it while
   their old logic still drives the actions.
2. **Routed rules on the controller**, APA shocking re-expressed as one rule
   and run in dry run beside `shock_automation.py` on the rig until the two
   logs agree, then switched over and the old class removed.
3. **Local rules in the module**, Loom's stimulus re-expressed as one, with
   the stimulus latency measured (photodiode on the screen into a TTL input)
   before and after.
4. **Editor**: rules on the Protocols page beside timed steps, menus from the
   manifest, local/routed and expected latency shown, enabled spans on the
   Gantt preview; `dev:mock` with a simulated tracked rat.
5. **Triggered recording**: `record_clip(pre_s, post_s)` on cameras (one
   buffered-clip implementation, habitat motion clips moved onto it),
   `ttl.edge` as the first event trigger, liveness for armed cameras.
6. **Block transitions** (`next_block` / `go_to_block`, blocks ending on
   time or count), role-based targets, module author's guide and template.
7. Later: `rfid.read` triggers, habitat motion → `record_clip`
   (waits on recording spans, session-protocol phase 4).

## Open questions

- APA: is the 0.5 s dwell fixed per experiment, or does it change between
  blocks? (Decides whether dwell is per rule or per block.)
- Loom: does anything besides the stimulus need to follow the zone (a TTL
  marker to ephys on each stimulus is the obvious one: a second local or
  routed rule on the same trigger)?
- Which tracked point tests the zone with a pose model: body centre, nose,
  or a choice per zone?
- Should a rule ever fire outside a recording session (e.g. habituation
  without recording)? APA says no for automated shocks today; keep that as
  the default.
