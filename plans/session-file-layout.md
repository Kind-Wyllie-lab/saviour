# Session file layout on the share

- **Status:** Proposed 2026-12-15, for v0.14 (before v1.0: the layout gets
  harder to change once labs hold years of data in it)
- **Owner:** ascottg
- **Related:** `plans/recording-file-hashing.md` (`SHA256SUMS` per folder),
  `plans/habitat-post-processing.md`, NWB export (`src/controller/nwb_convert.py`)

## Today

```
<share>/<session>/                         session = <name>[-<target>]-<HHMMSS>Z
  session_metadata.json, session_events.log, session_summary.txt,
  framesync_report.json
  <YYYYMMDD>/                              recording date of each segment
    framesync_report.json                  (also at the session root)
    <module name>/                         module.name, or module_id if unset
      <session>_<name>_<mac4>_(<seg>_<YYYYMMDD-HHMMSS>).ts|.flac|.csv
      ..._timestamps.csv (video) / ..._timestamps.txt (audio), ..._recording.json
      <session>_<name>_<mac4>_health_metadata_(<seg>_<stamp>).csv
      <session>_<name>_<mac4>_journal_(<stamp>).txt
      config.json, SHA256SUMS
<share>/_recovered/<session>/<date>/<module>/   export fallback
```

Seen on the desk fleet (`readback-124752Z`): the microphone module is named
`A` (habitat placement: mic module name = column), so its folder is `A` and
its files `..._A_4703_A1_(...)`, while unnamed modules land under their id
(`hailo_camera_0fcc`).

Where names are made: `src/modules/recording.py` (prefix
`<session>_<name>_<mac4>`, export path `<session>/<date>/<module name>`),
`camera_base.py:1556` and `microphone_module.py:_get_audio_filename` (the
`_(<seg>_<stamp>)` tag), `module.py:1684`, `export.py` (target folder,
`_recovered/`), controller `recording.py:_format_session_name`.

Where they are read: `export.py` (`_extract_session_from_filename`,
`_extract_date_from_filename`), `src/controller/compose.py` (`_SEGMENT_TAG`),
`session_groups.py` (`_SEGMENT`, health/journal detection),
`framesync_check.py` (segment regex, `*_health_metadata_*.csv` glob),
`nwb_convert.py` (skips health files), `video_compose.py`,
`tools/make_aligned_video.py`, `tools/analyse_framesync.py`,
`tools/verify_session.py`, `tools/session_by_group.py`,
`tools/usv_detect.py`, `tools/apa_track.py`.

## Problems, in order of cost to users

1. **Module folders are named inconsistently, after a user-set name.**
   Renaming a module mid-campaign splits its data over two folders; two
   modules given the same name share one folder (files differ only by the
   MAC suffix); a folder name doesn't say what kind of module it is.
2. **Diagnostics sit with the data.** Health CSVs, journal snapshots and
   `config.json` are beside the video/audio, so every consumer has to skip
   them (NWB, compose, `session_by_group`, anyone copying "the data").
3. **Brackets in filenames** (`_(0_20261215-124755)`) need quoting in every
   shell and break naive globs and some analysis tools.
4. **Session names carry a time but no date** (`-151658Z`), so the share
   root doesn't sort by date and the same name can recur on another day.
5. **Small inconsistencies:** audio timestamps `.txt`, video `.csv`;
   `framesync_report.json` at the root *and* per date; the session name
   repeated in full in every filename (useful for loose files, but long).
6. **No level above a session:** tests and real runs sit flat at the share
   root (27 folders on the desk controller today, mostly tests).

## Proposed layout (v2)

```
<share>/[<project>/]<session>/              session = <name>-<YYYYMMDD>T<HHMMSS>Z
  session.json                              session_metadata.json, renamed? (open q.)
  session_events.log, session_summary.txt, framesync_report.json
  layout.json                               {"layout": 2, ...} marker, see below
  <YYYYMMDD>/
    <module_id>/                            e.g. microphone_4703, hailo_camera_0fcc
      <session>_<module_id>[_<channel>]_seg<NNN>_<YYYYMMDD>T<HHMMSS>Z.<ext>
      <session>_<module_id>[_<channel>]_seg<NNN>_<stamp>_timestamps.csv
      SHA256SUMS
      _diagnostics/
        config.json
        <module_id>_health_seg<NNN>_<stamp>.csv
        <module_id>_journal_<stamp>.txt
        SHA256SUMS
```

Rules:

- **Folder = `module_id`**, which is stable (type + MAC). The user-set
  `module.name` and `module.group` (and AudioMoth labels) are recorded in
  `session_metadata.json` (per module, per day if they change) and in the
  module's `config.json`. Habitat placement keeps working from metadata, not
  folder names; `session_by_group.py` already builds group views as hard
  links, so a "by name" or "by box" view costs nothing.
- **Channel** is the sub-device where one module records several streams:
  AudioMoth label (`A1`), dual camera connector (`c1`, or its own module_id
  as today). No channel for single-stream modules.
- **Segment tag** `seg<NNN>_<YYYYMMDD>T<HHMMSS>Z`: no brackets, zero-padded
  so names sort, ISO 8601 basic with the `Z`. Only `[A-Za-z0-9._-]` in any
  name (session names are already sanitised to that).
- **Session name** gets the date: `<name>-<YYYYMMDD>T<HHMMSS>Z`. The target
  suffix (`-dual_camera-`) goes: it is in the metadata.
- **One timestamps format**: `_timestamps.csv` for audio too (the current
  `.txt` sidecar becomes CSV with a header; `audio_align` reads both).
- **`framesync_report.json`** at the session root only (per-day results as
  keys inside it).
- **`_diagnostics/`** holds config, health, journal (and later anything else
  that is about the recorder rather than the animal). Its own `SHA256SUMS`;
  the module folder's sums list data only.
- **Optional project level**: a session field `project` (free text,
  sanitised, default empty = today's flat layout). Picked in the New Session
  form from previous values; set per rig as a default. `_recovered/` stays
  at the share root.
- **`layout.json`** at the session root: `{"layout": 2}`. Readers branch on
  it; a session without it is layout 1. Written by the controller when the
  session is created.

## Compatibility

Years of layout-1 sessions exist, so every reader must accept both, for
good:

1. **One parser, shared.** `src/shared/session_files.py`: `parse_name(path)
   -> {session, module, channel, segment, start, kind}` for both layouts
   (`kind`: data / timestamps / recording_json / health / journal / config /
   sums), `module_dirs(session_dir)`, `diagnostics(module_dir)`,
   `layout(session_dir)`. Everything in "Where they are read" switches to
   it; the regexes scattered across `compose.py`, `session_groups.py`,
   `framesync_check.py`, `export.py` and the tools go. Tools stay runnable
   off the controller: `src/shared` is stdlib-only, and the tools already
   import from `src`.
2. **Readers first, writers later.** Ship the parser and switch every
   reader (release N), then switch the writers (release N+1), so a
   controller never meets a name it can't read, including a module that
   lags a release behind (module version sync, v0.13, makes that rare).
3. **No rewrite of old sessions by default.** A `tools/migrate_session.py`
   (dry run by default, hard links, updates `SHA256SUMS` paths but never
   recomputes hashes, writes `layout.json`) for labs that want one layout;
   never run automatically.
4. **Mixed sessions:** a session started under layout 1 stays layout 1 to
   its end (the controller tells modules the layout in `start_recording`;
   modules default to 1 when it's missing), so a multi-day habitat session
   spanning the upgrade doesn't change shape halfway.

## Phases

**Phase 1: shared parser + readers (½-1 day).** `session_files.py` with
tests over real layout-1 names from the desk share (camera, dual, mic,
TTL, sound, health, journal, `_recovered/`) and synthetic layout-2 names;
switch all readers; no output change.

**Phase 2: diagnostics subfolder + module folder by id (½ day).** Both
change only where modules write; behind `layout: 2` sent with
`start_recording`. Module name/group/labels into `session_metadata.json`.
Habitat placement and the Placement panel read names from metadata.

**Phase 3: names (½ day).** Segment tag without brackets, dated session
names, audio timestamps as CSV, single `framesync_report.json`.

**Phase 4: project level (½ day).** Session field, New Session form, rig
default, REST `project` on `POST /sessions`, session list grouping.

**Phase 5 (optional): `tools/migrate_session.py`.**

## Tests

- Parser: every layout-1 name in the desk share today parses to the same
  fields the old regexes gave; layout-2 round trip (build → parse); names
  with `-`/`_` in session and module names; `_recovered/`.
- A layout-2 session (desk fleet, all module types) through compose, NWB
  export, `framesync_check`, `session_by_group`, `verify_session --strict`
  and `usv_detect`; the same tools on a layout-1 session give unchanged
  output.
- Upgrade mid-session: a session started on layout 1 keeps writing layout 1
  after the controller is updated.

## Open questions

- Is the module's user-set name wanted in the **filename**? Settled
  2026-12-15: the habitat users have no analysis scripts yet, so id only.
  The view they want is **by box**: each AudioMoth with its box's camera
  (e.g. `A1/` = AudioMoth `A1` + camera group `A1`). `session_by_group.py`
  already files mic files by AudioMoth label when it names a group; make
  that the documented habitat view (generated at session end, hard links),
  so the raw tree stays by module and the box tree is what people open.
- Rename `session_metadata.json`? Cheap to keep; renaming only buys
  tidiness. Proposal: keep the name.
- Project level: free text, or a list managed on the controller? Start
  free text with suggestions.
- BIDS-like naming (`sub-`, `ses-`) was considered: our unit is a rig
  session with many animals (habitat), not a subject, so it fits badly;
  NWB export remains the standards route.
