"""Validation S1: test coverage of the core, grouped as the paper asks
(capture, sync, storage, controller), from a coverage.py JSON report.

  # pytest-cov needn't be in the main env: install it anywhere and point at it
  pip install --target /tmp/covlib pytest-cov
  PYTHONPATH=/tmp/covlib env/bin/python -m pytest -p pytest_cov --cov=src \\
      --cov-report=json:coverage.json --cov-report=
  python3 -m tools.validation.coverage_report coverage.json [--out DIR]

Writes coverage_report.md / .json: per group the statement coverage
(covered / statements), and per file in each group, lowest first.
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import os

GROUPS = {
    "capture": ["src/modules/camera_base.py", "src/modules/crop_geometry.py",
                "src/modules/variants/*camera*/*.py",
                "src/modules/variants/microphone/*.py", "src/modules/variants/ttl/*.py",
                "src/modules/variants/sound/*.py", "src/modules/variants/rfid/*.py"],
    "sync": ["src/*/ptp.py", "src/modules/*framesync*.py", "src/controller/*framesync*.py",
             "src/controller/audio_align.py", "src/controller/ephys_*.py",
             "src/shared/session_protocol.py", "src/shared/sd_watchdog.py"],
    "storage": ["src/modules/export.py", "src/controller/*export*.py",
                "src/controller/storage*.py", "src/modules/recording*.py",
                "src/controller/session*.py", "src/controller/nwb_*.py"],
    "controller": ["src/controller/controller.py", "src/controller/facade.py",
                   "src/controller/web.py", "src/controller/rest_api.py",
                   "src/controller/modules.py", "src/controller/communication.py",
                   "src/controller/recording*.py", "src/controller/rig_check.py"],
    "module core": ["src/modules/module.py", "src/modules/facade.py",
                    "src/modules/config.py", "src/modules/communication.py",
                    "src/modules/health.py"],
}
EXCLUDE = ["*/tests/*", "*/training/*", "*/test_*.py"]


def group_of(path: str) -> str | None:
    if any(fnmatch.fnmatch(path, e) for e in EXCLUDE):
        return None
    for g, pats in GROUPS.items():
        if any(fnmatch.fnmatch(path, p) for p in pats):
            return g
    return None


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("coverage_json")
    ap.add_argument("--out", default=".")
    a = ap.parse_args()
    with open(a.coverage_json) as f:
        cov = json.load(f)
    files = {os.path.relpath(p) if os.path.isabs(p) else p: v["summary"]
             for p, v in cov["files"].items()}
    res = {g: {"files": {}, "covered": 0, "statements": 0} for g in GROUPS}
    for p, s in files.items():
        g = group_of(p)
        if g:
            res[g]["files"][p] = round(s["percent_covered"], 1)
            res[g]["covered"] += s["covered_lines"]
            res[g]["statements"] += s["num_statements"]
    tot = cov["totals"]
    L = ["# Test coverage (S1)", "",
         f"Whole `src/`: {tot['percent_covered']:.1f}% of {tot['num_statements']} statements.", "",
         "| group | statements | covered |", "|---|---|---|"]
    for g, r in res.items():
        r["percent"] = round(100 * r["covered"] / r["statements"], 1) if r["statements"] else None
        L.append(f"| {g} | {r['statements']} | {r['percent']}% |")
    for g, r in res.items():
        L += ["", f"## {g}", ""]
        for p, pc in sorted(r["files"].items(), key=lambda kv: kv[1]):
            L.append(f"- {pc:5.1f}%  `{p}`")
    os.makedirs(a.out, exist_ok=True)
    with open(os.path.join(a.out, "coverage_report.json"), "w") as f:
        json.dump({"total": tot["percent_covered"], "groups": res}, f, indent=1)
    md = "\n".join(L) + "\n"
    with open(os.path.join(a.out, "coverage_report.md"), "w") as f:
        f.write(md)
    print(md)


if __name__ == "__main__":
    main()
