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

Post-Process -> New job -> File by box runs the same code (socket events
at the bottom).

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

from src.controller.session_summary import module_groups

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


def summary(session_dir: str) -> dict:
    """What the page shows before building: per group its modules, file
    count and size (cameras and the AudioMoths filed with them), modules
    with no group, and the existing by_group/ (when built)."""
    rows = plan(session_dir)
    groups: dict[str, dict] = {}
    for r in rows:
        g = groups.setdefault(r["group"], {"modules": [], "files": 0, "bytes": 0})
        if r["module"] not in g["modules"]:
            g["modules"].append(r["module"])
        g["files"] += 1
        g["bytes"] += r["bytes"]
    index = os.path.join(session_dir, OUT_NAME, "index.csv")
    built = os.path.getmtime(index) if os.path.isfile(index) else None
    return {"groups": dict(sorted(groups.items())), "files": len(rows),
            "built_at": built, "out_rel": OUT_NAME}


def register_socket_handlers(sio, share_path: str, *, is_admin, logger) -> None:
    """`get_session_groups` {session_name} -> `session_groups` (summary);
    `build_session_groups` {session_name, index_only} (admin) -> runs build
    in a thread, then `session_groups` with `result`. Errors ->
    `session_groups_error`."""
    import threading

    from flask import request

    from src.controller import nwb_convert

    def session_dir(name: str) -> str:
        if not name or not nwb_convert.safe_name(name):
            raise ValueError("Invalid session name")
        share = os.path.realpath(share_path)
        path = os.path.realpath(os.path.join(share, name))
        if not path.startswith(share + os.sep) or not os.path.isdir(path):
            raise ValueError(f"No exported data for '{name}' on the share")
        return path

    def get(data=None):
        sid = request.sid
        name = str((data or {}).get("session_name") or "")
        try:
            sio.emit("session_groups", {"session_name": name,
                                        **summary(session_dir(name))}, room=sid)
        except Exception as e:                               # noqa: BLE001 -- reported to the caller
            sio.emit("session_groups_error", {"session_name": name, "error": str(e)},
                     room=sid)

    def build_it(data=None):
        sid = request.sid
        d = data if isinstance(data, dict) else {}
        name = str(d.get("session_name") or "")
        if not is_admin():
            sio.emit("session_groups_error", {"session_name": name,
                     "error": "Sign in as admin to do that"}, room=sid)
            return
        try:
            path = session_dir(name)
        except ValueError as e:
            sio.emit("session_groups_error", {"session_name": name, "error": str(e)},
                     room=sid)
            return

        def run():
            try:
                res = build(path, index_only=bool(d.get("index_only")))
                logger.info(f"Filed {name} by group: {res['groups']}")
                sio.emit("session_groups", {"session_name": name, **summary(path),
                                            "result": res}, room=sid)
            except Exception as e:                           # noqa: BLE001 -- reported to the caller
                logger.exception("build_session_groups failed")
                sio.emit("session_groups_error", {"session_name": name,
                         "error": str(e)}, room=sid)

        threading.Thread(target=run, daemon=True, name="session-groups").start()

    sio.on_event("get_session_groups", get)
    sio.on_event("build_session_groups", build_it)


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
