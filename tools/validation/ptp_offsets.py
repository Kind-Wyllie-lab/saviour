"""Validation T2 / H5 (clock sync over time) and H10 (thermal) from the
health CSVs every module writes during a session (one row per heartbeat).

  python3 -m tools.validation.ptp_offsets <share_root> [--sessions GLOB]
      [--out DIR] [--step-us 100]

Each row carries ptp4l_offset_ns (the module's PHC against the controller's
grandmaster), phc2sys_offset_ns (system clock against the PHC) and the
min/max of both since the previous heartbeat, so the worst case between
heartbeats is covered, not only the sampled value. The error that matters
for timestamps is the system clock's against the grandmaster, bounded by
|ptp4l| + |phc2sys|; reported per module: median, p99 and max, the
fraction of time above the 1 ms criterion, and every step (a heartbeat-to-
heartbeat change of the bound above --step-us) with its time, so steps can
be matched to restarts and events in the session log.

H10: cpu_temp (°C) median/max and any heartbeat with a non-zero
`throttled` flag while recording.

Writes <out>/ptp_offsets.json, ptp_offsets.md and ptp_offsets.png.
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import os
import sys
from collections import defaultdict
from datetime import UTC, datetime

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tools.validation.sessions import find_sessions, read_csv  # noqa: E402

CRITERION_US = 1000.0


def _f(r, k):
    try:
        v = r.get(k)
        return float(v) if v not in (None, "", "None", "nan") else None
    except ValueError:
        return None


def collect(root: str, pattern: str) -> dict[str, list[dict]]:
    """module -> rows (t, bound_us, ptp_us, phc_us, temp, throttled, recording, session)."""
    out: dict[str, list[dict]] = defaultdict(list)
    for s in find_sessions(root):
        if not fnmatch.fnmatch(s.name, pattern):
            continue
        for m in s.modules:
            for c in m.health_csvs:
                for r in read_csv(c):
                    t = _f(r, "timestamp")
                    if t is None:
                        continue
                    p = [abs(x) for x in (_f(r, "ptp4l_offset_ns"), _f(r, "ptp4l_offset_ns_min"),
                                          _f(r, "ptp4l_offset_ns_max")) if x is not None]
                    q = [abs(x) for x in (_f(r, "phc2sys_offset_ns"), _f(r, "phc2sys_offset_ns_min"),
                                          _f(r, "phc2sys_offset_ns_max")) if x is not None]
                    thr = (r.get("throttled") or "0").strip()
                    out[m.module].append({
                        "t": t, "session": s.name,
                        "ptp_us": max(p) / 1e3 if p else None,
                        "phc_us": max(q) / 1e3 if q else None,
                        "bound_us": (max(p) + max(q)) / 1e3 if p and q else None,
                        "temp": _f(r, "cpu_temp"),
                        "throttled": thr not in ("0", "0x0", "", "False", "None"),
                        "recording": (r.get("recording") or "").strip() == "True"})
    for rows in out.values():
        rows.sort(key=lambda x: x["t"])
    return out


def analyse(data: dict[str, list[dict]], step_us: float) -> dict:
    res = {}
    for mod, rows in sorted(data.items()):
        b = np.array([r["bound_us"] for r in rows if r["bound_us"] is not None])
        t = np.array([r["t"] for r in rows if r["bound_us"] is not None])
        if not len(b):
            continue
        d = np.abs(np.diff(b))
        steps = [{"t_utc": datetime.fromtimestamp(t[i + 1], UTC).isoformat(timespec="seconds"),
                  "from_us": round(float(b[i]), 1), "to_us": round(float(b[i + 1]), 1),
                  "session": rows[i + 1]["session"]}
                 for i in np.nonzero(d > step_us)[0]]
        temps = [r["temp"] for r in rows if r["temp"] is not None]
        res[mod] = {
            "heartbeats": int(len(b)),
            "hours": round(float((t[-1] - t[0]) / 3600), 2) if len(t) > 1 else 0.0,
            "bound_us_p50": round(float(np.median(b)), 2),
            "bound_us_p99": round(float(np.percentile(b, 99)), 2),
            "bound_us_max": round(float(b.max()), 2),
            "frac_over_1ms": round(float(np.mean(b > CRITERION_US)), 5),
            "steps": steps,
            "temp_c_median": round(float(np.median(temps)), 1) if temps else None,
            "temp_c_max": round(float(max(temps)), 1) if temps else None,
            "throttled_while_recording": int(sum(r["throttled"] and r["recording"] for r in rows)),
        }
    return res


def plot(data, path):
    try:
        import matplotlib
    except ImportError:
        print("(no matplotlib: plot skipped; see tools/validation/README.md)")
        return
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    fig, ax = plt.subplots(figsize=(10, 4.5))
    for mod, rows in sorted(data.items()):
        pts = [(datetime.fromtimestamp(r["t"], UTC), r["bound_us"]) for r in rows
               if r["bound_us"] is not None]
        if pts:
            x, y = zip(*pts, strict=True)
            ax.plot(x, y, ".", ms=2, label=mod)
    ax.axhline(CRITERION_US, color="0.4", ls="--", lw=1)
    ax.set_yscale("log")
    ax.set_ylabel("|ptp4l| + |phc2sys| between heartbeats (µs)")
    ax.set_title("Module clock error bound vs controller grandmaster")
    ax.legend(fontsize=7, markerscale=4, ncol=2)
    fig.autofmt_xdate()
    fig.tight_layout()
    fig.savefig(path, dpi=130)


def report(res, root) -> str:
    L = ["# Clock sync (T2 / H5) and thermal (H10)", "", f"Root: `{root}`.", "",
         "Bound = |ptp4l offset| + |phc2sys offset|, worst of the sample and the "
         "min/max since the previous heartbeat. Criterion (proposed): p99 ≤ 1000 µs.", "",
         "| module | hours | heartbeats | p50 µs | p99 µs | max µs | time > 1 ms | steps | temp med/max °C | throttled while rec |",
         "|---|---|---|---|---|---|---|---|---|---|"]
    for mod, r in res.items():
        L.append(f"| {mod} | {r['hours']} | {r['heartbeats']} | {r['bound_us_p50']} | "
                 f"{r['bound_us_p99']} | {r['bound_us_max']} | {100 * r['frac_over_1ms']:.3f}% | "
                 f"{len(r['steps'])} | {r['temp_c_median']}/{r['temp_c_max']} | "
                 f"{r['throttled_while_recording']} |")
    worst = max((r["bound_us_p99"] for r in res.values()), default=float("nan"))
    L += ["", f"Worst module p99: {worst} µs → proposed T2 "
          f"{'PASS' if worst <= CRITERION_US else 'FAIL'} on this data.", "", "## Steps", ""]
    for mod, r in res.items():
        for s in r["steps"][:50]:
            L.append(f"- {mod} {s['t_utc']} ({s['session']}): {s['from_us']} → {s['to_us']} µs")
    return "\n".join(L) + "\n"


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("root")
    ap.add_argument("--sessions", default="*")
    ap.add_argument("--out", default=".")
    ap.add_argument("--step-us", type=float, default=100.0)
    a = ap.parse_args()
    data = collect(a.root, a.sessions)
    res = analyse(data, a.step_us)
    os.makedirs(a.out, exist_ok=True)
    with open(os.path.join(a.out, "ptp_offsets.json"), "w") as f:
        json.dump(res, f, indent=1)
    md = report(res, a.root)
    with open(os.path.join(a.out, "ptp_offsets.md"), "w") as f:
        f.write(md)
    plot(data, os.path.join(a.out, "ptp_offsets.png"))
    print(md)


if __name__ == "__main__":
    main()
