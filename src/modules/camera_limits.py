"""Per-camera load caps for camera types that share a Pi (dual_camera).

Pure arithmetic, no camera needed: the module clamps with ``capped_fps`` when
it configures the camera and refuses a config change with ``limit_problem``.
The numbers live in the type's config file (``camera._max_pixel_rate``,
``camera._max_fps``) so the camera card reads the same values.
"""

from __future__ import annotations

import math


def pixel_rate(width: float, height: float, fps: float) -> float:
    return float(width) * float(height) * float(fps)


def limit_problem(width, height, fps, max_pixel_rate, max_fps) -> str | None:
    """Why ``width`` x ``height`` @ ``fps`` is over the caps, or None if it fits.
    A missing value or cap counts as no limit."""
    try:
        w, h, f = float(width), float(height), float(fps)
    except (TypeError, ValueError):
        return None
    if max_fps and f > float(max_fps):
        return (f"{f:g} fps is over this Pi's limit of {float(max_fps):g} fps per "
                f"camera (two cameras share one Pi)")
    if max_pixel_rate and pixel_rate(w, h, f) > float(max_pixel_rate):
        best = max_fps_for(w, h, max_pixel_rate, max_fps)
        return (f"{w:g}x{h:g} at {f:g} fps is over this Pi's per-camera limit "
                f"(two cameras share one Pi); at this size the most is {best:g} fps")
    return None


def max_fps_for(width, height, max_pixel_rate, max_fps=None) -> float:
    """Highest whole fps that fits the caps at this output size."""
    caps = []
    if max_pixel_rate and width and height:
        caps.append(math.floor(float(max_pixel_rate) / (float(width) * float(height))))
    if max_fps:
        caps.append(math.floor(float(max_fps)))
    return float(max(1, min(caps))) if caps else math.inf


def capped_fps(width, height, fps, max_pixel_rate, max_fps) -> float:
    """``fps`` lowered to fit the caps (unchanged when it already fits)."""
    if limit_problem(width, height, fps, max_pixel_rate, max_fps) is None:
        return fps
    return min(float(fps), max_fps_for(width, height, max_pixel_rate, max_fps))
