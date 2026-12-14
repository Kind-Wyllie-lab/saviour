#!/usr/bin/env python3
"""File a session's recordings by module group (e.g. habitat box) without
moving anything.

Every module's exported ``config.json`` carries ``module.group``; set it to
the box ("B01") on each of that box's cameras. This builds

    <session>/by_group/<group>/<DATE>/<module folder>/<file>   (hard links)
    <session>/by_group/index.csv                              (one row per file)

The original ``<session>/<DATE>/<module>/`` tree is untouched and every
SAVIOUR tool keeps reading it. Hard links take no extra space and work over
the Samba share; deleting ``by_group/`` deletes no data. (Copying the session
elsewhere copies the linked files twice: copy one tree or the other.)

Audio: one microphone module serves several boxes through its AudioMoths,
so a microphone file goes to the box its AudioMoth's label names
(``..._<label>_(<seg>_<time>).flac``) when that label is a known group, else
to the microphone module's own group.

    python3 tools/session_by_group.py /home/pi/controller_share/<session>
    python3 tools/session_by_group.py <session> --index-only
    python3 tools/session_by_group.py <session> --out /elsewhere/same/disk

Rerunning rebuilds ``by_group/`` from scratch (configs changed between runs
are picked up).
"""
from __future__ import annotations

import argparse
import csv
import os
import re
import shutil
import sys
from datetime import UTC, datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from src.controller.session_summary import module_groups  # noqa: E402

UNGROUPED = "_ungrouped"
OUT_NAME = "by_group"
_DAY = re.compile(r"^\d{8}$")
# "..._<token>_(<seg>_<YYYYMMDD-HHMMSS>)..." -> token, seg, time
_SEGMENT = re.compile(r"_([^_]+)_\((\d+)_(\d{8}-\d{6})\)")
_SAFE = re.compile(r"[^A-Za-z0-9._-]+")

INDEX_COLUMNS = ["group", "date", "module", "file", "kind", "segment",
                 "segment_start_utc", "bytes"]


def kind_of(name: str) -> str:
    n = name.lower()
    if n == "config.json":
        return "config"
    if n.endswith((".ts", ".mp4", ".mkv", ".avi")):
        return "video"
    if n.endswith((".flac", ".wav")):
        return "audio"
    if "_timestamps" in n:
        return "timestamps"
    if "health_metadata" in n:
        return "health"
    if "_journal_" in n:
        return "journal"
    if n.endswith("_recording.json"):
        return "recording_info"
    if n.endswith(".csv"):
        return "events"
    return "other"


def safe_group(group: str) -> str:
    g = _SAFE.sub("_", (group or "").strip()).strip("._")
    return g or UNGROUPED


def plan(session_dir: str) -> list[dict]:
    """One dict per data file: group, date, module, file, kind, segment,
    segment_start_utc, bytes, src."""
    days = sorted(d for d in os.listdir(session_dir)
                  if _DAY.match(d) and os.path.isdir(os.path.join(session_dir, d)))
    day_dirs = [os.path.join(session_dir, d) for d in days]
    groups = {m: safe_group(g) for m, g in module_groups(day_dirs).items()}
    known = {g for g in groups.values() if g != UNGROUPED}

    rows = []
    for day, dd in zip(days, day_dirs):
        for module in sorted(os.listdir(dd)):
            md = os.path.join(dd, module)
            if module.startswith((".", "_")) or not os.path.isdir(md):
                continue
            own = groups.get(module, UNGROUPED)
            for name in sorted(os.listdir(md)):
                src = os.path.join(md, name)
                if not os.path.isfile(src):
                    continue
                kind = kind_of(name)
                m = _SEGMENT.search(name)
                token, seg, start = (m.groups() if m else (None, "", ""))
                group = own
                if kind in ("audio", "timestamps") and token and safe_group(token) in known:
                    group = safe_group(token)
                start_iso = ""
                if start:
                    start_iso = datetime.strptime(start, "%Y%m%d-%H%M%S").replace(
                        tzinfo=UTC).isoformat()
                rows.append({
                    "group": group, "date": day, "module": module, "file": name,
                    "kind": kind, "segment": seg, "segment_start_utc": start_iso,
                    "bytes": os.path.getsize(src), "src": src,
                })
    return rows


def build(session_dir: str, out_dir: str | None = None,
          index_only: bool = False) -> dict:
    session_dir = os.path.abspath(session_dir)
    out_dir = os.path.abspath(out_dir or os.path.join(session_dir, OUT_NAME))
    rows = plan(session_dir)

    tmp = out_dir + ".tmp"
    shutil.rmtree(tmp, ignore_errors=True)
    os.makedirs(tmp)
    linked = 0
    if not index_only:
        for r in rows:
            dest_dir = os.path.join(tmp, r["group"], r["date"], r["module"])
            os.makedirs(dest_dir, exist_ok=True)
            os.link(r["src"], os.path.join(dest_dir, r["file"]))
            linked += 1
    with open(os.path.join(tmp, "index.csv"), "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=INDEX_COLUMNS, extrasaction="ignore")
        w.writeheader()
        w.writerows(sorted(rows, key=lambda r: (r["group"], r["date"],
                                                r["module"], r["file"])))
    shutil.rmtree(out_dir, ignore_errors=True)
    os.replace(tmp, out_dir)

    per_group: dict[str, int] = {}
    for r in rows:
        per_group[r["group"]] = per_group.get(r["group"], 0) + 1
    return {"out": out_dir, "files": len(rows), "linked": linked,
            "groups": dict(sorted(per_group.items()))}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("session", help="session folder on the share")
    ap.add_argument("--out", help=f"output folder (default <session>/{OUT_NAME}; "
                                  "must be on the same disk for hard links)")
    ap.add_argument("--index-only", action="store_true",
                    help="write index.csv only, no links")
    a = ap.parse_args()
    if not os.path.isdir(a.session):
        ap.error(f"not a folder: {a.session}")
    res = build(a.session, a.out, a.index_only)
    print(f"{res['files']} files, {res['linked']} linked -> {res['out']}")
    for g, n in res["groups"].items():
        print(f"  {g}: {n} files")
    if UNGROUPED in res["groups"]:
        print(f"  ({UNGROUPED}: modules with no group in their config.json)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
