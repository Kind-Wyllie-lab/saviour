#!/usr/bin/env python3
"""Plot a camera module type's recording limits: output resolution against
frame rate, with the cap as a line (any setting on or left of it is allowed)
and the settings measured on hardware marked with what they did.

The line comes from the type's config (`camera._max_pixel_rate`,
`camera._max_fps`), so it follows the caps when they change; the measured
points come from src/shared/camera_limits_measured.json (add a run there).

    env-val/bin/python tools/plot_camera_limits.py            # dual_camera
    env-val/bin/python tools/plot_camera_limits.py --out x.png

Needs matplotlib (the env-val venv has it).
"""
from __future__ import annotations

import argparse
import json
import os

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Measured settings live in src/shared/camera_limits_measured.json (the
# camera card's chart reads the same file).
MEASURED_JSON = os.path.join(ROOT, "src", "shared", "camera_limits_measured.json")

# Labels on the docs figure: one label covers both over-limit 2304x1296 points.
_DOC_NOTES = {
    (2304, 1296, 30): "24 h in SAVIOUR:\n0.3% dropped",
    (2304, 1296, 40): None,
    (2304, 1296, 50): "@40 and @50:\nonly ~32 fps delivered",
    (1920, 1080, 40): "1 h in SAVIOUR: 2 of\n144k frames dropped",
}


def load_measured(module_type: str) -> list[tuple]:
    with open(MEASURED_JSON) as f:
        rows = json.load(f).get(module_type, [])
    out = []
    for r in rows:
        key = (r["width"], r["height"], r["fps"])
        out.append((*key, r["result"], _DOC_NOTES.get(key, r.get("note"))))
    return out


# Reference palette (dataviz skill), light surface.
INK, INK2 = "#191919", "#666666"
GRID, AXIS = "#e7e7e7", "#c2c2c2"
LINE = "#257de0"
RESULT_STYLE = {
    # marker, face, edge, legend label
    "clean": ("o", "#0aac23", "#0aac23", "Recorded clean"),
    "drops": ("D", "#fbb315", "#8a5a00", "Recorded, a few frames dropped"),
    "slower": ("X", "#dc3c3d", "#dc3c3d", "Couldn't keep the frame rate"),
}


def load_caps(module_type: str) -> tuple[float, float]:
    path = os.path.join(ROOT, "src", "modules", "variants", module_type,
                        f"{module_type}_config.json")
    with open(path) as f:
        cam = json.load(f)["camera"]
    return float(cam["_max_pixel_rate"]), float(cam["_max_fps"])


def plot(module_type: str, out: str) -> None:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    import numpy as np

    rate, max_fps = load_caps(module_type)
    points = load_measured(module_type)

    # Heights of 16:9 outputs; the line is the highest 16:9 output allowed
    # at each frame rate (width x height x fps <= rate, fps <= max_fps).
    def h_at(fps):
        return np.sqrt(rate * 9 / 16 / fps)

    x_max = max_fps * 1.1
    y_top = 1500
    fps = np.linspace(rate / ((16 / 9) * y_top ** 2), max_fps, 400)
    heights = h_at(fps)

    fig, ax = plt.subplots(figsize=(8, 5.2), dpi=150)
    fig.patch.set_facecolor("#ffffff")
    ax.set_facecolor("#ffffff")

    # Allowed region: on or left of the line (one polygon, one shade).
    ax.fill(np.concatenate([[0, 0], fps, [max_fps]]),
            np.concatenate([[0, y_top], heights, [0]]),
            color=LINE, alpha=0.08, linewidth=0)
    ax.plot(fps, heights, color=LINE, linewidth=2, solid_capstyle="round")
    ax.plot([max_fps, max_fps], [0, heights[-1]], color=LINE, linewidth=2,
            solid_capstyle="round")
    ax.annotate(
        f"Limit per camera\n{rate / 1e6:.1f} million pixels/s,\nat most {max_fps:g} fps",
        xy=(h_rate_fps := rate / ((16 / 9) * 1296 ** 2), 1296),
        xytext=(h_rate_fps + 9, 1390), color=LINE, fontsize=9,
        va="center", ha="left")
    ax.text(2, 640, "Allowed: any setting\non or left of the line",
            color=INK2, fontsize=9)

    seen = set()
    for w, h, f, result, note in points:
        marker, face, edge, label = RESULT_STYLE[result]
        ax.scatter([f], [h], marker=marker, s=90, c=face, edgecolors=edge,
                   linewidths=1.2, zorder=3,
                   label=None if result in seen else label)
        seen.add(result)
        if note is None:
            continue
        right = f >= max_fps * 0.75 and result != "slower"
        ax.annotate(f"{w}x{h} @{f:g}\n{note}" if result != "slower"
                    else f"{w}x{h}\n{note}", (f, h),
                    xytext=(-8 if right else 8, -6),
                    textcoords="offset points", fontsize=7.5, color=INK,
                    va="top", ha="right" if right else "left")

    # Common outputs on the y axis.
    ticks = [(480, "854x480"), (720, "1280x720"), (864, "1536x864"),
             (1080, "1920x1080"), (1296, "2304x1296")]
    ax.set_yticks([t for t, _ in ticks], [lab for _, lab in ticks])
    ax.set_xticks(range(0, int(x_max) + 1, 10))
    ax.set_xlim(0, x_max)
    ax.set_ylim(0, y_top)
    ax.set_xlabel("Frame rate (fps)", color=INK2)
    ax.set_ylabel("Recorded resolution (16:9)", color=INK2)
    ax.tick_params(colors=INK2, labelsize=8.5, length=0)
    ax.grid(color=GRID, linewidth=0.8)
    ax.set_axisbelow(True)
    for side in ("top", "right"):
        ax.spines[side].set_visible(False)
    for side in ("left", "bottom"):
        ax.spines[side].set_color(AXIS)
    ax.set_title(f"{module_type}: recording limits with both cameras running",
                 loc="left", color=INK, fontsize=11.5, pad=12)
    leg = ax.legend(loc="lower left", bbox_to_anchor=(0, 0.02), frameon=False,
                    fontsize=8.5, labelcolor=INK2)
    for h in leg.legend_handles:
        h.set_sizes([60])
    fig.tight_layout()
    fig.savefig(out, facecolor=fig.get_facecolor())
    print(out)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--type", default="dual_camera")
    ap.add_argument("--out", default=None)
    a = ap.parse_args()
    out = a.out or os.path.join(ROOT, "docs", "readthedocs", "images",
                                f"{a.type}_limits.png")
    plot(a.type, out)


if __name__ == "__main__":
    main()
