"""Live frame-clock fit for camera FrameSync monitoring.

Each camera fits a straight line to its last few seconds of frame timestamps
(``SensorTimestamp`` converted to PTP-disciplined wall time) and puts the fit
in its heartbeat (``ModuleHealthSnapshot.frame_clock``). Because every camera
stamps on the same PTP timebase, the controller can then place a sync
client's frames on the server's frame grid and read the phase offset between
them, live, without the per-frame CSVs:

* a locked client holds a constant offset (any fixed 0..period value is
  normal, see ``docs/HARDWARE_NOTES.md``); only *changes* matter;
* a client that has lost lock keeps its own sensor clock, so its offset
  walks steadily (tens of ppm = ~1 ms/min at 30 fps) and its period differs
  from the server's.

libcamera's own ``SyncTimer`` can't tell us this: it counts down to the sync
point and then just keeps going negative.

Pure functions, numpy only; used by ``camera_base`` (fit) and
``controller/framesync_live.py`` (offsets).
"""

from __future__ import annotations

from collections.abc import Sequence

import numpy as np

# Frames older than this (relative to the newest) are left out of the fit.
DEFAULT_WINDOW_S = 10.0
# Fewer frames than this and the fit is too noisy to compare across modules.
MIN_FRAMES = 30


def fit_frame_clock(ts_ns: Sequence[int], window_s: float = DEFAULT_WINDOW_S,
                    min_frames: int = MIN_FRAMES) -> dict | None:
    """Fit ``t = t0 + period * k`` to the newest ``window_s`` of timestamps.

    Dropped frames are handled by numbering each frame from the previous one
    (``k += round(gap / median_gap)``), so a gap of two periods counts as one
    missed frame rather than bending the line.

    Returns ``{"t_ns", "period_ns", "jitter_p95_us", "n", "span_s"}`` where
    ``t_ns`` is the *fitted* time of the newest frame (less noisy than its raw
    stamp) and ``jitter_p95_us`` the p95 |residual| of the camera's own frame
    times about the line. None when there are too few frames.
    """
    if len(ts_ns) < min_frames:
        return None
    ts = np.asarray(ts_ns, dtype=np.int64)
    ts = ts[ts >= ts[-1] - int(window_s * 1e9)]
    if ts.size < min_frames:
        return None
    gaps = np.diff(ts)
    pos = gaps[gaps > 0]
    if pos.size < min_frames - 1:
        return None
    med = float(np.median(pos))
    if med <= 0:
        return None
    steps = np.maximum(1, np.rint(gaps / med)).astype(np.int64)
    k = np.concatenate(([0], np.cumsum(steps))).astype(np.float64)
    rel = (ts - ts[0]).astype(np.float64)
    period, intercept = np.polyfit(k, rel, 1)
    if period <= 0:
        return None
    resid = rel - (period * k + intercept)
    return {
        "t_ns": int(ts[0]) + int(round(intercept + period * k[-1])),
        "period_ns": float(period),
        "jitter_p95_us": round(float(np.percentile(np.abs(resid), 95)) / 1e3, 2),
        "n": int(ts.size),
        "span_s": round(float(rel[-1]) / 1e9, 2),
    }


def wrap_ns(x: float, period_ns: float) -> float:
    """Fold ``x`` into [-period/2, period/2)."""
    return (x + period_ns / 2) % period_ns - period_ns / 2


def phase_offset_ns(client: dict, server: dict) -> float | None:
    """Offset of the client's frames from the server's nearest frame, in ns,
    folded into [-period/2, period/2). The server's grid is extrapolated to the
    client's fitted frame time (heartbeats are taken at different moments)."""
    try:
        period = float(server["period_ns"])
        dt = float(int(client["t_ns"]) - int(server["t_ns"]))
    except (KeyError, TypeError, ValueError):
        return None
    if period <= 0:
        return None
    return wrap_ns(dt, period)


def period_mismatch_ppm(client: dict, server: dict) -> float | None:
    """How far the client's frame period is from the server's, in ppm.
    ~0 while locked; the two sensors' crystal mismatch (or a different fps)
    when not."""
    try:
        ps = float(server["period_ns"])
        pc = float(client["period_ns"])
    except (KeyError, TypeError, ValueError):
        return None
    if ps <= 0:
        return None
    return (pc - ps) / ps * 1e6
