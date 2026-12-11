"""Live FrameSync lock check: is each sync client still phase-locked to its
server while recording?

Every camera's heartbeat carries a frame-clock fit (``frame_clock``, see
``src/shared/frame_clock.py``). On each new client heartbeat the controller
places the client's newest frame on the server's frame grid and gets a phase
offset. A locked client holds that offset (any fixed value is fine); one that
has lost lock walks away from it on its own sensor clock. So the check is on
the offset's *change* since the client was first seen in the recording:

* ``drifted``: the offset has moved more than ``warn_us`` (default 1000 µs,
  never more than a quarter frame) on two heartbeats in a row, or the client's
  frame period is far off the server's (a different fps, or so far off that
  the offset can't be followed between heartbeats);
* ``relocked``: after a drift, the offset has held still (within
  ``stable_us``) for at least ``stable_secs`` and ``stable_samples``
  heartbeats. It is then the new baseline, and the step is reported. The
  time span matters: a client sliding steadily at ~1.4 µs/s moved only
  ~84 µs over three 30 s heartbeats and was wrongly called locked again
  (dual camera rig, 2026-12-11).

The post-hoc ``framesync_check`` still gives the verdict on the whole run;
this only makes a lost lock visible while it can still be fixed.

Pure state, no I/O: ``recording.py`` feeds it and turns events into session
warnings; ``sync_overview`` shows ``snapshot()``.
"""

from __future__ import annotations

import time
from collections import deque
from dataclasses import dataclass, field

from src.shared import frame_clock

DEFAULTS = {
    # Offset change from the client's baseline that counts as lost lock (µs);
    # capped at a quarter of the frame period.
    "framesync_live_drift_warn_us": 1000.0,
    # Spread of the last stable_samples offsets that counts as locked again.
    "framesync_live_stable_us": 100.0,
    "framesync_live_stable_samples": 3,
    # ...and for at least this long, so a slow steady slide isn't "stable".
    "framesync_live_stable_secs": 120.0,
    # Consecutive over-threshold heartbeats before warning.
    "framesync_live_strikes": 2,
    # A period mismatch this large is lost lock outright (ppm). Locked
    # clients sit near 0; two free-running sensors differ by tens of ppm.
    "framesync_live_period_ppm_warn": 500.0,
    # Seconds after recording start before the first sample is used, so the
    # baseline is taken once the client has synced to the new start point.
    "framesync_live_settle_secs": 30.0,
}


def thresholds(rec_cfg: dict | None) -> dict:
    """DEFAULTS overlaid with any ``recording.<key>`` values."""
    out = dict(DEFAULTS)
    for k in DEFAULTS:
        if rec_cfg and rec_cfg.get(k) is not None:
            out[k] = float(rec_cfg[k])
    return out


@dataclass
class _Pair:
    server: str
    baseline_ns: float
    last_ns: float
    period_ns: float
    accum_ns: float = 0.0             # unwrapped offset change since baseline
    strikes: int = 0
    drifted: bool = False
    last_hb: float = 0.0
    history: deque = field(default_factory=lambda: deque(maxlen=64))  # (t, accum_ns)
    ppm: float | None = None
    jitter_us: float | None = None


@dataclass
class LockEvent:
    module_id: str
    kind: str          # "drifted" | "relocked"
    message: str


class FrameSyncLiveTracker:
    """Per-session state; one instance per controller, keyed by session."""

    def __init__(self):
        self._pairs: dict[str, dict[str, _Pair]] = {}   # session -> client -> pair

    def reset(self, session_name: str) -> None:
        self._pairs.pop(session_name, None)

    def forget(self, session_name: str, keep: set[str]) -> list[str]:
        """Drop clients no longer recording in the session (so a re-armed
        camera gets a fresh baseline). Returns those that were drifted, whose
        warning the caller should clear."""
        pairs = self._pairs.get(session_name, {})
        gone = [m for m in pairs if m not in keep]
        drifted = [m for m in gone if pairs[m].drifted]
        for m in gone:
            del pairs[m]
        return drifted

    def update(self, session_name: str, clocks: dict[str, dict],
               heartbeat_ts: dict[str, float], thr: dict,
               now: float | None = None) -> list[LockEvent]:
        """Feed the current frame clocks of a session's recording cameras.

        ``clocks``: module_id -> frame_clock dict (with ``sync_mode``);
        ``heartbeat_ts``: module_id -> that heartbeat's timestamp, so the same
        heartbeat isn't counted twice. Returns transitions only."""
        now = time.time() if now is None else now
        pairs = self._pairs.setdefault(session_name, {})
        servers = [m for m, c in clocks.items() if c.get("sync_mode") == "server"]
        if len(servers) != 1:
            return []      # none (or a role change in flight): nothing to compare to
        server_id = servers[0]
        server = clocks[server_id]
        events: list[LockEvent] = []

        for mid, clock in clocks.items():
            if clock.get("sync_mode") != "client":
                continue
            hb = float(heartbeat_ts.get(mid) or 0.0)
            offset = frame_clock.phase_offset_ns(clock, server)
            if offset is None:
                continue
            period = float(server["period_ns"])
            ppm = frame_clock.period_mismatch_ppm(clock, server)
            pair = pairs.get(mid)
            if pair is None or pair.server != server_id:
                pairs[mid] = _Pair(server=server_id, baseline_ns=offset,
                                   last_ns=offset, period_ns=period, last_hb=hb,
                                   ppm=ppm, jitter_us=clock.get("jitter_p95_us"))
                pairs[mid].history.append((hb or now, 0.0))
                continue
            if hb and hb <= pair.last_hb:
                continue            # same heartbeat as last time
            pair.last_hb = hb
            pair.accum_ns += frame_clock.wrap_ns(offset - pair.last_ns, period)
            pair.last_ns = offset
            pair.period_ns = period
            pair.ppm = ppm
            pair.jitter_us = clock.get("jitter_p95_us")
            pair.history.append((hb or now, pair.accum_ns))

            warn_ns = min(thr["framesync_live_drift_warn_us"] * 1e3, period / 4)
            ppm_bad = ppm is not None and abs(ppm) > thr["framesync_live_period_ppm_warn"]
            if not pair.drifted:
                if ppm_bad or abs(pair.accum_ns) > warn_ns:
                    pair.strikes += 1
                else:
                    pair.strikes = 0
                if pair.strikes >= int(thr["framesync_live_strikes"]):
                    pair.drifted = True
                    events.append(LockEvent(mid, "drifted",
                                            self._drift_message(mid, pair, ppm_bad)))
            else:
                n = int(thr["framesync_live_stable_samples"])
                span = thr["framesync_live_stable_secs"]
                hist = list(pair.history)
                covered = bool(hist) and hist[-1][0] - hist[0][0] >= span
                recent = [a for t, a in hist if t >= hist[-1][0] - span] if hist else []
                if (not ppm_bad and covered and len(recent) >= n
                        and max(recent) - min(recent) <= thr["framesync_live_stable_us"] * 1e3):
                    step_us = pair.accum_ns / 1e3
                    pair.drifted = False
                    pair.strikes = 0
                    pair.baseline_ns = offset
                    pair.accum_ns = 0.0
                    pair.history.clear()
                    pair.history.append((hb or now, 0.0))
                    events.append(LockEvent(
                        mid, "relocked",
                        f"{mid} locked to {server_id} again, {step_us:+.0f} µs "
                        "from where it started (frames before and after the "
                        "step are aligned differently)"))
        return events

    @staticmethod
    def _rate_us_per_s(pair: _Pair) -> float | None:
        h = list(pair.history)
        if len(h) < 2 or h[-1][0] <= h[0][0]:
            return None
        return (h[-1][1] - h[0][1]) / 1e3 / (h[-1][0] - h[0][0])

    def _drift_message(self, mid: str, pair: _Pair, ppm_bad: bool) -> str:
        if ppm_bad:
            return (f"FrameSync lost: {mid}'s frame period is {pair.ppm:+.0f} ppm "
                    f"off {pair.server}'s (different fps or not following the server)")
        rate = self._rate_us_per_s(pair)
        rate_s = f", drifting {rate:+.1f} µs/s" if rate is not None else ""
        return (f"FrameSync drift: {mid} has moved {pair.accum_ns / 1e3:+.0f} µs "
                f"against {pair.server} since the recording started{rate_s}")

    def snapshot(self) -> dict[str, dict]:
        """module_id -> live lock state, for the System -> Sync tab."""
        out = {}
        for session, pairs in self._pairs.items():
            for mid, p in pairs.items():
                out[mid] = {
                    "session": session,
                    "server": p.server,
                    "state": "drifted" if p.drifted else "locked",
                    "offset_us": round(p.last_ns / 1e3, 1),
                    "change_us": round(p.accum_ns / 1e3, 1),
                    "drift_us_per_s": (None if (r := self._rate_us_per_s(p)) is None
                                       else round(r, 2)),
                    "period_ppm": None if p.ppm is None else round(p.ppm, 1),
                    "jitter_p95_us": p.jitter_us,
                    "updated": p.last_hb or None,
                }
        return out
