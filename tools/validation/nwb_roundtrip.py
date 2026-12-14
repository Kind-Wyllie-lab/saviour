"""Validation D4: export sessions to NWB, inspect them, and read them back
against the source files.

  env-nwb/bin/python -m tools.validation.nwb_roundtrip <session_dir> [...]
      --out DIR [--no-video]

Per session: `tools/export_nwb.py` → <out>/<session>.nwb (the share is not
written to); `nwbinspector` with the DANDI config (critical / best-practice
counts); then pynwb reads the file back and checks
- video: one ImageSeries per segment, the external file resolves from the
  .nwb, timestamps strictly increasing, count ≤ the timestamp CSV's rows
  (pre-stage rows are dropped on purpose) and the last timestamp equal to
  the CSV's last row;
- audio: samples in the TimeSeries = frames in the FLAC;
- TTL: edges per pin = rows per pin in the TTL CSV;
- sound events: rows in the events table = rows in the module's CSV;
- data files in the session that no NWB object comes from (e.g. a module
  type the converter doesn't map), listed so the gap is visible.

Writes <out>/nwb_roundtrip.json and .md.
"""

from __future__ import annotations

import argparse
import collections
import json
import os
import subprocess
import sys

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
from tools.validation.sessions import find_sessions, read_csv  # noqa: E402

MAPPED = ("_timestamps.csv", ".ts", ".mp4", ".flac", "_timestamps.txt", "_recording.json",
          "config.json", "_health_metadata_", "_journal_", "_protocol.json",
          "markers.csv", "_shock", "_sound_events")


def ttl_counts(path: str) -> dict[int, int]:
    c: dict[int, int] = collections.Counter()
    for r in read_csv(path):
        try:
            c[int(r["pin_number"])] += 1
        except (KeyError, ValueError):
            pass
    return dict(c)


def check(session_dir: str, out: str, video: bool) -> dict:
    name = os.path.basename(session_dir.rstrip("/"))
    nwb_path = os.path.join(out, f"{name}.nwb")
    args = [sys.executable, os.path.join(ROOT, "tools", "export_nwb.py"), session_dir,
            "--output", nwb_path, "--overwrite", "--subject-id", "validation", "--age", "P90D"]
    if not video:
        args.append("--no-video")
    r = subprocess.run(args, capture_output=True, text=True, timeout=7200)
    rec: dict = {"session": name, "export_rc": r.returncode,
                 "export_tail": (r.stderr or r.stdout)[-600:] if r.returncode else ""}
    if r.returncode != 0 or not os.path.isfile(nwb_path):
        return rec
    rec["size_mb"] = round(os.path.getsize(nwb_path) / 1e6, 2)

    ins = subprocess.run([sys.executable, "-m", "src.controller.nwb_inspect", nwb_path, "--json"],
                         capture_output=True, text=True, cwd=ROOT, timeout=3600)
    try:
        rep = json.loads(ins.stdout)
        msgs = rep.get("messages", rep if isinstance(rep, list) else [])
        imp = collections.Counter(m.get("importance", "?") for m in msgs)
        rec["inspector"] = dict(imp)
        rec["inspector_critical"] = [f"{m.get('check_function_name')}: {m.get('message')}"[:200]
                                     for m in msgs if "CRITICAL" in str(m.get("importance"))][:10]
    except ValueError:
        rec["inspector"] = {"error": (ins.stderr or ins.stdout)[-300:]}

    from pynwb import NWBHDF5IO
    from pynwb.image import ImageSeries
    problems, counts = [], collections.Counter()
    sessions = [s for s in find_sessions(os.path.dirname(session_dir.rstrip("/")))
                if s.name == name]
    mods = sessions[0].modules if sessions else []
    with NWBHDF5IO(nwb_path, "r") as io:
        nwb = io.read()
        acq = nwb.acquisition
        # video
        for m in mods:
            for v in m.videos:
                csvs = [c for c in m.frame_csvs if os.path.basename(c).startswith(
                    os.path.basename(v).rsplit(".", 1)[0])]
                series = [s for s in acq.values() if isinstance(s, ImageSeries)
                          and os.path.basename(s.external_file[0]) == os.path.basename(v)]
                if not video:
                    continue
                if not series:
                    problems.append(f"video {os.path.basename(v)}: no ImageSeries")
                    continue
                s = series[0]
                counts["video"] += 1
                ext = os.path.normpath(os.path.join(out, s.external_file[0]))
                if not os.path.isfile(ext):
                    problems.append(f"{s.name}: external file doesn't resolve ({s.external_file[0]})")
                ts = np.asarray(s.timestamps[:])
                if np.any(np.diff(ts) <= 0):
                    problems.append(f"{s.name}: timestamps not strictly increasing")
                if csvs:
                    rows = read_csv(csvs[0])
                    if len(ts) > len(rows):
                        problems.append(f"{s.name}: {len(ts)} timestamps > {len(rows)} CSV rows")
                    last = int(rows[-1]["timestamp_ns"])
                    t0 = nwb.session_start_time.timestamp()
                    err_ms = abs((t0 + ts[-1]) - last / 1e9) * 1e3
                    if err_ms > 1.0:
                        problems.append(f"{s.name}: last timestamp off the CSV by {err_ms:.1f} ms")
        # audio
        import soundfile
        for m in mods:
            for a in m.audio:
                frames = soundfile.info(a).frames
                hits = [s for s in acq.values() if os.path.basename(a) in (s.description or "")]
                if not hits:
                    problems.append(f"audio {os.path.basename(a)}: no TimeSeries")
                    continue
                counts["audio"] += 1
                n = hits[0].data.shape[0]
                if n != frames:
                    problems.append(f"{hits[0].name}: {n} samples vs {frames} in the FLAC")
        # TTL
        for m in mods:
            for c in m.match(ext=(".csv",)):
                b = os.path.basename(c)
                if not m.module.startswith("ttl") or "_health_" in b or "_timestamps" in b:
                    continue
                for pin, n in ttl_counts(c).items():
                    hits = [s for k, s in acq.items() if k.startswith("ttl") and k.endswith(f"pin{pin}")
                            and m.module.replace("_", "") in k.replace("_", "")]
                    if not hits:
                        problems.append(f"TTL {m.module} pin {pin}: no IntervalSeries ({n} edges)")
                        continue
                    counts["ttl_pins"] += 1
                    got = len(hits[0].data[:])
                    if got != n:
                        problems.append(f"{hits[0].name}: {got} edges vs {n} CSV rows")
        # sound events
        for m in mods:
            for c in m.match("_sound_events", ext=(".csv",)):
                n = len(read_csv(c))
                key = next((k for k in (nwb.events or {}) if k.startswith("sound") and
                            m.module.replace("_", "") in k.replace("_", "")), None)
                if key is None:
                    problems.append(f"sound events {m.module}: no events table ({n} rows)")
                    continue
                counts["sound_event_tables"] += 1
                got = len(nwb.events[key].to_dataframe())
                if got != n:
                    problems.append(f"{key}: {got} rows vs {n} in the CSV")
        rec["acquisition"] = sorted(acq.keys())[:40]
    # files no NWB object comes from
    # A module's main TTL CSV is "<session>_<module>_(<seg>_<time>).csv".
    unmapped = sorted({os.path.basename(f) for m in mods for f in m.files
                       if not any(t in os.path.basename(f) for t in MAPPED)
                       and not (m.module.startswith("ttl") and f.endswith(").csv"))})
    rec.update({"checked": dict(counts), "problems": problems, "unmapped_files": unmapped})
    return rec


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("sessions", nargs="+")
    ap.add_argument("--out", required=True)
    ap.add_argument("--no-video", action="store_true")
    a = ap.parse_args()
    os.makedirs(a.out, exist_ok=True)
    res = [check(s, a.out, not a.no_video) for s in a.sessions]
    with open(os.path.join(a.out, "nwb_roundtrip.json"), "w") as f:
        json.dump(res, f, indent=1)
    L = ["# NWB export round trip (D4)", ""]
    for r in res:
        L += [f"## {r['session']}", "",
              f"- export: {'ok' if r['export_rc'] == 0 else 'FAILED'}"
              + (f", {r.get('size_mb')} MB" if r.get("size_mb") else "")]
        if r["export_rc"]:
            L.append(f"  ```\n  {r['export_tail']}\n  ```")
            continue
        L.append(f"- nwbinspector: {r.get('inspector')}")
        L += [f"  - CRITICAL {c}" for c in r.get("inspector_critical", [])]
        L.append(f"- read back and checked: {r.get('checked')}")
        L += [f"  - PROBLEM {p}" for p in r["problems"]] or ["  - no problems"]
        L.append(f"- data files not represented in the NWB: {', '.join(r['unmapped_files']) or 'none'}")
        L.append("")
    md = "\n".join(L) + "\n"
    with open(os.path.join(a.out, "nwb_roundtrip.md"), "w") as f:
        f.write(md)
    print(md)


if __name__ == "__main__":
    main()
