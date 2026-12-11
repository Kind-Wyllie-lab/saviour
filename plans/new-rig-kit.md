# New rig kit: bringing a rig into SAVIOUR without touching the core

Status: proposed 2026-12-11, the goal that `event-triggers.md` and
`frontend-rig-templates.md` serve. Nothing built beyond what those list.

## The goal (agreed 2026-12-11)

Bringing a new rig into SAVIOUR should be:

1. **Arrange existing frontend elements** into a rig template (pages +
   dashboard widgets), optionally adding rig-specific cards.
2. **Write a module type** for any new hardware, which:
   - does the hardware interfacing,
   - declares its **settings** (so it gets a correct settings card for free),
   - declares the **actions** it can take and **triggers** it can fire,
   so protocols and rules can coordinate it from the frontend.
3. Nothing else: no edits to the controller, `web.py`, the protocol engine,
   the Settings page or another rig's code.

Measure of done: someone outside the project adds a rig by following the
author's guide, and their diff touches only `src/modules/variants/<type>/`,
an optional card folder and a template file.

## What an author does, and what's missing for each

| Step | Today | Missing | Where |
|---|---|---|---|
| Module skeleton, deps, service | `variants/template/` + `variant.conf.example` | a fuller example (one action, one trigger, one setting of each kind, a health check) | this plan |
| Settings card | `GenericConfigCard` guesses fields from the JSON values; real types need a hand-written card (camera, mic, TTL, sound, DMX all have one) | a **settings schema** the module declares | this plan |
| Actions | `@command()` RPCs; protocol actions hard-coded for TTL + sound | `@action` + manifest | `session-protocol.md` (capability manifest) |
| Triggers | APA/Loom status messages handled by name on the controller | `@trigger` + rules | `event-triggers.md` |
| Rig UI | build-time variants | templates, widget registry | `frontend-rig-templates.md` |
| Rig-specific card | edit `ConfigCard.jsx`'s `if (module.type === ...)` chain | cards registered by type | this plan |
| Expected hardware | `rig.expected` per variant | carried in the template | `frontend-rig-templates.md` |
| Checking it works | ad hoc | a conformance test | this plan |

## Settings schema

The module's config JSON keeps its values; a sibling `_schema` block (like
TTL's existing `_mode_settings_schema`) describes them, using the same small
type system as action parameters (one vocabulary for both):

```json
"_schema": {
  "lever.debounce_ms": {"type": "number", "unit": "ms", "min": 0, "max": 500,
                        "label": "Debounce", "help": "Ignore bounces shorter than this"},
  "lever.pin": {"type": "pin", "label": "Lever input"},
  "lever.mode": {"type": "enum", "values": ["press", "release", "both"]},
  "lever.calibration_file": {"type": "file", "from": "uploads"},
  "lever.advanced.poll_hz": {"type": "number", "advanced": true},
  "lever.locked_while_recording": true
}
```

- `GenericConfigCard` renders from it: right input per type, units, ranges
  checked before Save, labels and help, an Advanced section, fields locked
  while recording. Keys without a schema keep today's guessed rendering, so
  nothing existing breaks.
- The **module validates** against the same schema in `set_config` and
  refuses out-of-range values (today silent flooring is a known bug class,
  e.g. `apa-shock-setpoint-validation.md`), so REST and the UI get the same
  answer.
- Tabs come from the top-level sections as today, ordered/labelled by the
  schema.
- Existing hand-written cards stay; a schema just makes them unnecessary for
  new types. Migrate opportunistically (RFID first: it's on the generic card
  already).

## Cards: from schema alone to fully custom, in layers

The schema alone gives a correct card, but camera, sound and TTL show what
real cards add (~5,400 lines between camera, sound, TTL and mic today).
Surveyed 2026-12-11, the recurring patterns:

| Pattern | Seen in | Layer |
|---|---|---|
| Typed fields, units, ranges, help | all | schema |
| Fields shown only for a mode (`when`) | TTL per-pin mode settings (`_mode_settings_schema`), camera tabs per type (Tracking, Shock Zone, AI) | schema |
| **Collections**: a table of like items, add/remove, per-row schema | TTL pins and LED strips, sound outputs, mic AudioMoths | schema |
| Items found by the module, not typed in (pins on this Pi, detected outputs, attached AudioMoths) | TTL, sound, mic | schema (`options_from: "status.<key>"`) |
| Buttons that run an action (Test line, Test output, Reboot, sync self-test) | TTL, sound, mic | layout → manifest action |
| Live values beside fields (levels, detected card, line confirmed) | mic, sound, TTL | layout → status key |
| A preview pane beside the fields | camera, mic monitor | layout (`preview: stream / spectrogram`) |
| Uploads into a module-owned file list | camera (.hef), sound library | schema (`type: file`, `upload: true`) |
| Rich editors: crop/view on the image, zone and mask drawing, sound generator, protocol remap, sync wiring guide | camera, sound, TTL | custom component |

So four layers, each usable without the next:

1. **Schema only**: tabs from sections, typed fields, `when` conditions,
   collections, module-supplied options, validation, lock while recording.
   Enough for RFID, DMX's settings, the template module, most new types.
2. **Schema + layout** (`_layout` in the config, data not code): tab order
   and grouping, a preview pane, action buttons bound to manifest actions
   (with their parameters as a small form and the result shown), live status
   values bound to heartbeat keys, collection display (table vs cards).
   Target: the **mic and TTL cards are expressible at this layer** apart
   from the TTL sync guide.
3. **Schema + layout + custom field editors**: a field or tab whose editor
   is a registered component (`"editor": "camera-view"`, `"zone-polygons"`,
   `"sound-generator"`), from the `rigs/` folder or the core library. The
   card around it stays generic. Shared editors (polygon zones on a
   snapshot is wanted by APA, Loom, habitat masks and the trigger plan's
   zones) live in the core so every rig gets them.
4. **Fully custom card**, registered by type, which can still embed
   `<SchemaTab>` / `<SchemaFields>` for its ordinary parts.

The test of the design is migrating our own cards down the layers: mic to
layer 2, TTL to 2-3, sound to 3 (library + generator as editors), camera to 3
(view editor, zones, mask, AI upload as editors). Where one can't go lower,
that's a missing pattern, added to the layout vocabulary only if a second
card wants it, otherwise left as a custom editor. Don't grow the layout
language into a UI framework: past a handful of patterns, React is the
better layout language.

## Rig-specific cards and widgets

Custom React code is sometimes right (the habitat map, a lever-press
histogram). Registration by type instead of editing a shared `if` chain:

- A folder `src/controller/frontend/src/rigs/<name>/` holding cards and
  widgets, each exporting `{type: "lever", card: LeverCard}` or
  `{widget: "lever-histogram", component: ...}`, found with a Vite
  `import.meta.glob` at build time. The core imports nothing by name.
- **Build-time, not runtime JS loading.** Loading code from a module or a
  template at runtime would put arbitrary JS in the admin's browser from
  anything on the LAN; even under the closed-LAN threat model that's a step
  too far for a convenience. A lab with custom cards rebuilds (as today);
  a lab without them never does.
- A custom card can wrap the generic one (`<SchemaFields section="lever"/>`
  plus its own tab) rather than replace it, so it keeps Export, copy/paste
  and locking for free.

## Conformance test

`pytest --module-type <type>` (a shared fixture in `src/modules/tests`) runs
any module type against a mock comms layer and checks: config loads and
every key has a schema; `set_config` refuses an out-of-range value; every
`@action` and `@trigger` is in the manifest with valid parameter types;
start/stop recording produces files that export; health and liveness report.
Every in-tree type passes it, which is also how we find where ours fall
short.

## The proof: a worked example

Build one small rig end to end, only through the kit, and write the author's
guide (`docs/readthedocs/new_rig.md`) from doing it. Candidate: **lever /
nose-poke + pellet dispenser**: a `lever` module (GPIO input, `press`
trigger, `dispense` action, debounce and pin settings), a rule "on press →
dispense, refractory 2 s", a template with a dashboard of existing widgets
plus one press-count widget. Small, common in labs, exercises every part.
(Or the beam-break + high-speed camera clip case in `event-triggers.md`,
which exercises triggered recording too.)

## Order

1. Manifest (`@action`, `@trigger`) and settings schema share one type
   vocabulary: design them together, build the schema first (it's useful
   alone and smallest): layer 1, then layer 2 with the mic card migrated as
   its proof, then layer 3 editors as cards move down.
2. Event triggers (`event-triggers.md`), templates
   (`frontend-rig-templates.md`), card registration.
3. Conformance test, then the worked example and guide; the example's diff
   touching anything outside the kit is a bug in the kit.
