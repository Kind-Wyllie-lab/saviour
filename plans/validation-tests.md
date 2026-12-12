# Validation tests for the paper

38 tests (brief pasted 2026-12-11), worked through by an agent: scripts in
`tools/validation/`, reports in `docs/validation/<ID>.md` with the method,
data/commit, numbers and plots, a proposed pass/fail, and what couldn't be
checked. Bench tests need a person; the agent writes the protocol and the
analysis and asks via ntfy. Pass criteria are proposals until agreed.

Status: **todo** · **ready** (script exists, needs data/run) · **partial**
(evidence on the desk rig, not the full test) · **done** · **blocked** (why).

## Data the tests need

- **Habitat 9-week logs** (H1-H10, D1-D3 at scale, T2 over 24 h+): on a
  server at 192.168.1.2 on the `habitat2` controller's LAN (may have been
  deleted). `habitat2` is on the tailnet but refuses this controller's SSH;
  access asked 2026-12-11.

## Split between sessions (agreed 2026-12-11)

saviour-95: R5, D1-D4, T2/H5/H10, S1-S5, the other H tests. "V0.12 targets
planning": bench tests T1, T3-T10, R1-R4, P1-P3, C1 (outputs under
`docs/validation/bench/`, `tools/validation/bench_*.py`).
- **Desk rig** (`/home/pi/controller_share`, 23 sessions): D1-D3, T2/T9
  short runs, T8 sound.

## Timing and sync

| ID | Status | Notes |
|---|---|---|
| T1 Frame sync (LED flash) | todo, bench | LED on a TTL pin seen by all cameras; protocol + flash-detection script to write. `framesync_report.json` gives the software view already. |
| T2 Clock sync ≥ 24 h | partial | `docs/validation/T2.md`: desk rig worst p99 7.1 µs, no steps (pass on that data). Still: a ≥ 24 h run (24 h dual run ends 2026-12-12 15:17; habitat = H5). |
| T3 Audio-video sync | partial | `docs/AV_SYNC_TEST.md`, `tools/av_sync_check.py`; audio side now anchored to 0.1 ms (TTL→AudioMoth). Camera term (~+4 ms) open; 24 h run needed. |
| T4 TTL in → out latency | todo, bench | needs a rule (in → out), i.e. event triggers; today only a pyControl/host path. Could measure input timestamp vs scope instead. |
| T5 TTL timestamp accuracy | partial | Open Ephys alignment exists (`ephys_data.py`); TTL out vs scope edges ~0.04 ms late (2026-11-16). Independent reference run needed. |
| T6 Ephys alignment | partial | Ephys alignment job on Post-Process; needs a real ephys session to report residuals. |
| T7 Closed-loop latency | todo, bench | APA: zone frame time vs `activate_shock` in `_shock_decisions.csv` (agent part possible from APA sessions) + scrambler output on a scope; Loom: photodiode. |
| T8 Stimulus onset | partial | Sound: after the fix + 5.6 ms offset, onset vs TTL −0.14 ms median, p5-p95 ±0.5 ms (150 cues, 21 kHz tone, 2 AudioMoths at 1 m, 2026-12-11). Still: startle noise burst, p99/max over ≥1000, LED onset (photodiode). |
| T9 Frame rate under load | partial | dual camera at the cap: 0 drops with no preview, 0.5-1.5 % with both previews watched (fixed: 15 fps preview cap, not yet deployed); Hailo + preview + record combination still to run. |
| T10 On-device inference | partial | `lp_hailo_bench.py`: ~29 frames/s with windowed decode (2026-12-01) vs 30 fps camera: borderline. |

## Habitat endurance (9-week logs) — all blocked on the data

H1 uptime, H2 completeness, H3 dropped frames, H4 audio gaps, H5 sync
drift, H6 RFID vs video, H7 storage/network, H8 failures, H9 lighting,
H10 thermal. Scripts written against the session layout will run on it as
soon as it's reachable: `data_integrity.py` (H2-H4 in part),
`ptp_offsets.py` (H5, H10).

## Data integrity

| ID | Status | Notes |
|---|---|---|
| D1 Files decode | ready | `data_integrity.py` (ffprobe/ffmpeg decode, frames vs `encoded_frames`, audio vs sidecar span, SHA-256 recorded; no reference hashes until file hashing ships). |
| D2 Timestamps | ready | same script: monotonic, duplicates, gaps vs `dropped_before`; event CSV order. |
| D3 Session metadata | ready | same script. Likely gap: software version and module list aren't in `session_metadata.json` (version only in health CSVs). |
| D4 NWB export | done | `docs/validation/D4.md`: two bugs found and fixed (timestamps up to 1 s late in absolute time; sound events not exported); then 0 critical, all streams round-trip. APA/Loom/ephys sessions not on this controller. |

## Robustness and operations

| ID | Status | Notes |
|---|---|---|
| R1 Power loss ×50 | todo, bench | needs a switchable PoE port or smart plug; agent can script the cycle + checks. |
| R2 Network loss | partial | liveness/re-arm built and exercised; formal unplug test to run (agent can down the switch port if managed, else a person). |
| R3 Cold install | todo, bench | a new person; agent prepares the checklist and question log. |
| R4 Scale | todo | controller CPU/network per module from existing sessions, extrapolated; then a bench run with mock modules. |
| R5 Security | done (one decision) | `docs/validation/R5.md`: no live secrets (old Supabase anon key in history to retire); rpcbind fixed; VNC/sshd added to the doc; default password **not forced** (project decision). Image scan at S5. |

## Software

| ID | Status | Notes |
|---|---|---|
| S1 CI and coverage | done | `docs/validation/S1.md`: CI green; 71% overall (sync 80, controller 69, storage 66, capture 60). |
| S2 HIL tests | done | `docs/validation/S2.md`: per-function hardware status; paper-critical gaps: T1/T5 independent timing, TTL input accuracy, RFID path, 24 h PTP-health fix. |
| S3 Licence audit | done (two to resolve) | `docs/validation/S3.md`: code deps pass (2 weak copyleft as libraries); Ultralytics-trained YOLO weights (AGPL) and `dog_bark.wav` (unknown source) need a decision. |
| S4 Docs match code | partial | `docs/validation/S4.md`: REST doc complete; OpenAPI spec was 3 routes behind (fixed + test). Quick-start vs install still to do (with R3). |
| S5 Reproducible release | done (note) | `docs/validation/S5.md`: v0.11 builds in a fresh venv, 3,286 pass; 2 time-of-day failures (fixed on staging). No image build exists to test. |

## Paradigm demos

P1 PPI, P2 fear conditioning, P3 APA: bench + agent (animals). C1 cost:
agent, needs BOM prices (some in the hardware docs).
