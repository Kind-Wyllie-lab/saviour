#!/usr/bin/env python3
"""Check a SAVIOUR session folder against its SHA256SUMS files.

Every module folder on the share (<session>/<date>/<module>/, and
_recovered/<session>/...) holds a SHA256SUMS written as each file was
exported. This checks every listed file and also reports data files with no
entry, which `sha256sum -c` can't tell you. Standard library only, so it
runs anywhere a copy of the data ends up (NAS, archive, years later).

    python3 tools/verify_session.py /path/to/share/<session> [more ...] [--json]

Exit 0 when every listed file matches and none is missing; 1 otherwise.
Files with no entry are reported but don't fail the check unless --strict
(sessions exported before hashing shipped have none).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys

SUMS = "SHA256SUMS"
# Written by the controller or by export itself, not hashed at the source.
NOT_DATA_PREFIXES = ("export_manifest_",)
NOT_DATA = {SUMS, "config.json", "framesync_report.json"}


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while buf := f.read(1024 * 1024):
            h.update(buf)
    return h.hexdigest()


def parse_sums(text: str) -> dict[str, str]:
    out = {}
    for line in text.splitlines():
        if len(line) >= 67 and line[64] == " " and line[65] in " *":
            out[line[66:]] = line[:64].lower()
    return out


def _is_data(name: str) -> bool:
    return (name not in NOT_DATA and not name.startswith(NOT_DATA_PREFIXES)
            and not name.startswith("PENDING_") and not name.endswith(".tmp"))


def check_folder(folder: str) -> dict:
    with open(os.path.join(folder, SUMS)) as f:
        listed = parse_sums(f.read())
    r = {"folder": folder, "ok": [], "mismatch": [], "missing": [], "unlisted": []}
    for name, digest in sorted(listed.items()):
        path = os.path.join(folder, name)
        if not os.path.isfile(path):
            r["missing"].append(name)
        elif sha256_file(path) != digest:
            r["mismatch"].append(name)
        else:
            r["ok"].append(name)
    for name in sorted(os.listdir(folder)):
        if (os.path.isfile(os.path.join(folder, name)) and _is_data(name)
                and name not in listed):
            r["unlisted"].append(name)
    return r


def module_folders(root: str):
    """(folder, has_sums) for every folder holding data files."""
    for dirpath, _dirs, files in os.walk(root):
        data = [f for f in files if _is_data(f)]
        if SUMS in files:
            yield dirpath, True
        elif data and os.path.relpath(dirpath, root) != ".":
            yield dirpath, False


def verify(root: str) -> dict:
    report = {"session": root, "folders": [], "unhashed_folders": []}
    for folder, has_sums in module_folders(root):
        if has_sums:
            report["folders"].append(check_folder(folder))
        else:
            report["unhashed_folders"].append(folder)
    return report


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("sessions", nargs="+")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--strict", action="store_true",
                    help="unlisted data files and unhashed folders fail too")
    a = ap.parse_args(argv)
    bad = False
    reports = []
    for root in a.sessions:
        rep = verify(root)
        reports.append(rep)
        for f in rep["folders"]:
            bad |= bool(f["mismatch"] or f["missing"])
            bad |= a.strict and bool(f["unlisted"])
        bad |= a.strict and bool(rep["unhashed_folders"])
        bad |= not rep["folders"] and not rep["unhashed_folders"]
    if a.json:
        print(json.dumps(reports, indent=1))
    else:
        for rep in reports:
            print(f"== {rep['session']}")
            if not rep["folders"] and not rep["unhashed_folders"]:
                print("  no data found")
            for f in rep["folders"]:
                rel = os.path.relpath(f["folder"], rep["session"])
                print(f"  {rel}: {len(f['ok'])} ok"
                      + "".join(f", {len(f[k])} {k}" for k in
                                ("mismatch", "missing", "unlisted") if f[k]))
                for k in ("mismatch", "missing", "unlisted"):
                    for name in f[k]:
                        print(f"    {k.upper()}: {name}")
            for folder in rep["unhashed_folders"]:
                print(f"  {os.path.relpath(folder, rep['session'])}: no {SUMS}")
        print("FAIL" if bad else "OK")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
