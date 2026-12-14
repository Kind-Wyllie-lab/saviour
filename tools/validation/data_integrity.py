"""Validation D1-D3: do recorded files decode, are timestamp streams sane,
and does every session carry its metadata.

  python3 -m tools.validation.data_integrity <share_root> [--full-decode]
      [--sessions GLOB] [--out DIR]

D1  every video/audio file opens and decodes (ffprobe packet count; with
    --full-decode a full ffmpeg decode to null, slow on long recordings);
    video frame count vs the frames the recording metadata says were encoded
    (_recording.json encoded_frames) and the timestamp CSV's rows; audio
    duration vs the span of its sidecar; SHA-256 of every file (there are no
    reference hashes until recording file hashing ships, so this records
    them rather than checks them).
D2  per-frame timestamp CSVs: monotonic, no duplicate frame ids or times,
    intervals > 1.5x the median counted as gaps (and compared with the
    CSV's own dropped_before); TTL and sound-event CSVs: time order.
D3  per session: session_metadata.json, a config.json per module, a
    protocol file when the session ran one, the software version (health
    CSV `version` column) and the module list.

Writes <out>/data_integrity.json and data_integrity.md.
"""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import os
import subprocess
import sys

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tools.validation.sessions import find_sessions, read_csv  # noqa: E402


def sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def probe(path: str) -> dict:
    """Packets, duration and codec from ffprobe; error text if it fails."""
    cmd = ["ffprobe", "-v", "error", "-count_packets", "-select_streams", "0",
           "-show_entries", "stream=codec_name,nb_read_packets,duration,sample_rate"
           ":format=duration", "-of", "json", path]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
    if r.returncode != 0:
        return {"ok": False, "error": (r.stderr or "ffprobe failed").strip()[:300]}
    d = json.loads(r.stdout or "{}")
    st = (d.get("streams") or [{}])[0]
    dur = st.get("duration") or (d.get("format") or {}).get("duration")
    return {"ok": True, "codec": st.get("codec_name"),
            "packets": int(st["nb_read_packets"]) if st.get("nb_read_packets") else None,
            "duration_s": float(dur) if dur not in (None, "N/A") else None,
            "sample_rate": int(st["sample_rate"]) if st.get("sample_rate") else None,
            "stderr": r.stderr.strip()[:300]}


def full_decode(path: str) -> dict:
    r = subprocess.run(["ffmpeg", "-v", "error", "-i", path, "-f", "null", "-"],
                       capture_output=True, text=True, timeout=7200)
    errs = [ln for ln in r.stderr.splitlines() if ln.strip()]
    return {"ok": r.returncode == 0 and not errs, "errors": len(errs),
            "first_error": errs[0][:200] if errs else None}


def audio_sidecar_span(txt: str) -> float | None:
    """Seconds from STARTED to the last LAT wall time in a mic sidecar."""
    start = last = None
    try:
        with open(txt) as f:
            for ln in f:
                p = ln.split()
                if p and p[0] == "STARTED":
                    start = float(p[1])
                elif p and p[0] == "LAT" and len(p) >= 3:
                    last = float(p[2])
    except OSError:
        return None
    return (last - start) if start and last else None


def check_frames(path: str) -> dict:
    rows = read_csv(path)
    if not rows:
        return {"rows": 0, "ok": False, "problem": "empty"}
    ts = np.array([int(r["timestamp_ns"]) for r in rows if r.get("timestamp_ns")], dtype=np.int64)
    ids = [r.get("frame_id") for r in rows]
    d = np.diff(ts) / 1e6
    med = float(np.median(d)) if len(d) else float("nan")
    dropped_col = sum(int(r["dropped_before"]) for r in rows
                      if (r.get("dropped_before") or "").strip().lstrip("-").isdigit())
    gaps = d[d > 1.5 * med] if len(d) else d
    est_missing = int(np.sum(np.round(gaps / med) - 1)) if len(gaps) else 0
    out = {"rows": len(rows), "non_monotonic": int(np.sum(d <= 0)),
           "duplicate_times": int(len(ts) - len(np.unique(ts))),
           "duplicate_ids": int(len(ids) - len(set(ids))),
           "median_interval_ms": round(med, 3),
           "gaps_over_1_5x": int(len(gaps)), "frames_missing_est": est_missing,
           "dropped_before_total": dropped_col,
           "max_interval_ms": round(float(d.max()), 3) if len(d) else None}
    out["ok"] = out["non_monotonic"] == 0 and out["duplicate_times"] == 0 \
        and out["duplicate_ids"] == 0
    return out


def check_event_order(path: str, col_candidates=("Timestamp_nanoseconds", "Timestamp (ns)",
                                                  "timestamp_ns")) -> dict:
    rows = read_csv(path)
    col = next((c for c in col_candidates if rows and c in rows[0]), None)
    if not rows or col is None:
        return {"rows": len(rows), "ok": True, "note": "no time column"}
    t = np.array([int(float(r[col])) for r in rows if r.get(col)], dtype=np.int64)
    back = int(np.sum(np.diff(t) < 0))
    return {"rows": len(rows), "out_of_order": back, "ok": back == 0}


def run(root: str, pattern: str, full: bool, hashes: bool) -> dict:
    res = {"root": root, "sessions": []}
    for s in find_sessions(root):
        if not fnmatch.fnmatch(s.name, pattern):
            continue
        srec = {"session": s.name, "files": [], "frames": [], "events": [], "d3": {}}
        versions, mod_list = set(), []
        protocol_files = []
        for m in s.modules:
            mod_list.append(m.module)
            for v in m.videos:
                rec = {"file": os.path.relpath(v, root), "kind": "video", **probe(v)}
                meta = v.rsplit(".", 1)[0] + "_recording.json"
                if os.path.isfile(meta):
                    with open(meta) as f:
                        rj = json.load(f)
                    rec["encoded_frames"] = rj.get("encoded_frames")
                    rec["csv_rows_written"] = rj.get("csv_rows_written")
                    if rec.get("packets") is not None and rj.get("encoded_frames"):
                        rec["frames_vs_encoded"] = rec["packets"] - rj["encoded_frames"]
                if full:
                    rec["decode"] = full_decode(v)
                if hashes:
                    rec["sha256"] = sha256(v)
                srec["files"].append(rec)
            for a in m.audio:
                rec = {"file": os.path.relpath(a, root), "kind": "audio", **probe(a)}
                side = a.rsplit(".", 1)[0] + "_timestamps.txt"
                span = audio_sidecar_span(side) if os.path.isfile(side) else None
                if span and rec.get("duration_s"):
                    rec["sidecar_span_s"] = round(span, 3)
                    rec["duration_minus_sidecar_s"] = round(rec["duration_s"] - span, 3)
                if full:
                    rec["decode"] = full_decode(a)
                if hashes:
                    rec["sha256"] = sha256(a)
                srec["files"].append(rec)
            for c in m.frame_csvs:
                srec["frames"].append({"file": os.path.relpath(c, root), **check_frames(c)})
            for c in m.match(ext=(".csv",)):
                b = os.path.basename(c)
                if "_health_metadata_" in b:
                    for r in read_csv(c):
                        if r.get("version"):
                            versions.add(r["version"])
                elif "_timestamps" not in b:
                    srec["events"].append({"file": os.path.relpath(c, root),
                                           **check_event_order(c)})
            protocol_files += m.match("_protocol", ext=(".json",))
        md = s.metadata or {}
        srec["d3"] = {
            "session_metadata": bool(s.metadata) and not md.get("_unreadable"),
            "modules": sorted(set(mod_list)),
            "modules_missing_config": sorted({m.module for m in s.modules
                                              if not os.path.isfile(os.path.join(m.path, "config.json"))}),
            "protocol_files": len(protocol_files),
            "protocol_in_metadata": bool(md.get("protocol")),
            "software_versions": sorted(versions),
            "module_list_in_metadata": any(k in md for k in ("modules", "module_ids")),
            "version_in_metadata": any(k in md for k in ("software_version", "version")),
        }
        res["sessions"].append(srec)
    return res


def summarise(res: dict) -> str:
    L = ["# Data integrity (D1-D3)", "", f"Root: `{res['root']}`, "
         f"{len(res['sessions'])} session(s).", ""]
    files = [f for s in res["sessions"] for f in s["files"]]
    bad = [f for f in files if not f.get("ok") or (f.get("decode") and not f["decode"]["ok"])]
    L += ["## D1 Files decode", "",
          f"{len(files)} files ({sum(f['kind'] == 'video' for f in files)} video, "
          f"{sum(f['kind'] == 'audio' for f in files)} audio); {len(bad)} failed to open/decode.", ""]
    for f in bad:
        L.append(f"- FAIL `{f['file']}`: {f.get('error') or f.get('decode', {}).get('first_error')}")
    mism = [f for f in files if f.get("frames_vs_encoded")]
    L += ["", f"Video frames in file vs `encoded_frames`: {len(mism)} file(s) differ."]
    for f in mism:
        L.append(f"- `{f['file']}`: {f['packets']} in file, {f['encoded_frames']} encoded "
                 f"({f['frames_vs_encoded']:+d}), CSV rows {f.get('csv_rows_written')}")
    ad = [f for f in files if "duration_minus_sidecar_s" in f]
    if ad:
        dv = [f["duration_minus_sidecar_s"] for f in ad]
        L += ["", f"Audio duration minus sidecar span: median {np.median(dv):+.3f} s, "
              f"range {min(dv):+.3f} to {max(dv):+.3f} s over {len(ad)} file(s)."]
    frames = [f for s in res["sessions"] for f in s["frames"]]
    L += ["", "## D2 Timestamps", "",
          f"{len(frames)} frame timestamp CSV(s): "
          f"{sum(f['non_monotonic'] for f in frames if 'non_monotonic' in f)} non-monotonic steps, "
          f"{sum(f.get('duplicate_times', 0) for f in frames)} duplicate times, "
          f"{sum(f.get('duplicate_ids', 0) for f in frames)} duplicate ids.", ""]
    tot_rows = sum(f["rows"] for f in frames)
    tot_miss = sum(f.get("frames_missing_est", 0) for f in frames)
    L.append(f"Gaps: {tot_miss} frames missing by interval over {tot_rows} rows "
             f"({100 * tot_miss / max(1, tot_rows + tot_miss):.2f}%).")
    for f in frames:
        if not f["ok"]:
            L.append(f"- FAIL `{f['file']}`: {json.dumps({k: f[k] for k in ('non_monotonic', 'duplicate_times', 'duplicate_ids') if k in f})}")
    ev = [e for s in res["sessions"] for e in s["events"]]
    L += ["", f"{len(ev)} event CSV(s): {sum(not e['ok'] for e in ev)} with out-of-order rows."]
    L += ["", "## D3 Session metadata", "",
          "| session | metadata | modules | missing config | protocol files | version(s) | module list in metadata | version in metadata |",
          "|---|---|---|---|---|---|---|---|"]
    for s in res["sessions"]:
        d = s["d3"]
        L.append(f"| {s['session']} | {'yes' if d['session_metadata'] else 'NO'} | "
                 f"{len(d['modules'])} | {', '.join(d['modules_missing_config']) or '-'} | "
                 f"{d['protocol_files']} | {', '.join(d['software_versions']) or 'NONE'} | "
                 f"{'yes' if d['module_list_in_metadata'] else 'no'} | "
                 f"{'yes' if d['version_in_metadata'] else 'no'} |")
    return "\n".join(L) + "\n"


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("root")
    ap.add_argument("--sessions", default="*")
    ap.add_argument("--full-decode", action="store_true")
    ap.add_argument("--no-hash", action="store_true")
    ap.add_argument("--out", default=".")
    a = ap.parse_args()
    res = run(a.root, a.sessions, a.full_decode, not a.no_hash)
    os.makedirs(a.out, exist_ok=True)
    with open(os.path.join(a.out, "data_integrity.json"), "w") as f:
        json.dump(res, f, indent=1)
    md = summarise(res)
    with open(os.path.join(a.out, "data_integrity.md"), "w") as f:
        f.write(md)
    print(md)


if __name__ == "__main__":
    main()
