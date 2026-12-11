"""Live FrameSync lock check: frame-clock fit (src/shared/frame_clock.py),
the tracker (framesync_live.py), the recording-monitor hook and the Sync tab
fields (sync_overview)."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import numpy as np
import pytest

from src.controller import framesync_live as fl
from src.controller import sync_overview as so
from src.shared import frame_clock as fc

P30 = 1e9 / 30          # ns


def _frames(t_end_s, period_ns, phase_ns=0.0, n=300, jitter_ns=0.0, drop=(),
            seed=0):
    """n frame timestamps ending near t_end_s on a grid of period_ns."""
    rng = np.random.default_rng(seed)
    k_end = int(t_end_s * 1e9 / period_ns)
    ks = [k for k in range(k_end - n + 1, k_end + 1) if k not in drop]
    return [int(round(k * period_ns + phase_ns + rng.normal(0, jitter_ns or 1e-9)))
            for k in ks]


class TestFit:
    def test_recovers_period_and_newest_frame(self):
        ts = _frames(1000.0, P30, phase_ns=1234.0, jitter_ns=5_000)
        fit = fc.fit_frame_clock(ts)
        assert fit["period_ns"] == pytest.approx(P30, rel=1e-5)
        assert abs(fit["t_ns"] - ts[-1]) < 10_000
        assert 3 < fit["jitter_p95_us"] < 15
        assert fit["n"] == 300

    def test_dropped_frames_dont_bend_the_line(self):
        ts = _frames(1000.0, P30, drop={29900, 29950, 29951})
        fit = fc.fit_frame_clock(ts)
        assert fit["period_ns"] == pytest.approx(P30, rel=1e-6)
        assert fit["jitter_p95_us"] < 1

    def test_too_few_frames(self):
        assert fc.fit_frame_clock(_frames(1000.0, P30, n=10)) is None

    def test_window_trims_old_frames(self):
        fit = fc.fit_frame_clock(_frames(1000.0, P30, n=900), window_s=10.0)
        assert fit["n"] <= 301


class TestPhase:
    def test_offset_extrapolated_across_heartbeats(self):
        server = fc.fit_frame_clock(_frames(1000.0, P30))
        # Client's heartbeat 17 s later, frames 2 ms after the server's.
        client = fc.fit_frame_clock(_frames(1017.0, P30, phase_ns=2e6))
        assert fc.phase_offset_ns(client, server) == pytest.approx(2e6, abs=2_000)
        assert abs(fc.period_mismatch_ppm(client, server)) < 1

    def test_offset_wraps_to_half_frame(self):
        server = fc.fit_frame_clock(_frames(1000.0, P30))
        client = fc.fit_frame_clock(_frames(1000.0, P30, phase_ns=P30 - 1e6))
        assert fc.phase_offset_ns(client, server) == pytest.approx(-1e6, abs=2_000)


def _clock(t_end, period, phase=0.0, mode="client"):
    c = fc.fit_frame_clock(_frames(t_end, period, phase_ns=phase))
    c["sync_mode"] = mode
    return c


def _run(tracker, client_phase_fn, client_period=P30, steps=10, dt=30.0,
         thr=None, t0=1000.0):
    thr = thr or fl.thresholds({})
    events = []
    for i in range(steps):
        t = t0 + i * dt
        clocks = {"srv": _clock(t, P30, mode="server"),
                  "cli": _clock(t + 3, client_period, client_phase_fn(t + 3))}
        events += [(i, e.kind) for e in tracker.update(
            "s", clocks, {"srv": t, "cli": t + 3}, thr, now=t + 5)]
    return events


class TestTracker:
    def test_locked_client_never_warns(self):
        tr = fl.FrameSyncLiveTracker()
        assert _run(tr, lambda t: 3e6) == []
        snap = tr.snapshot()["cli"]
        assert snap["state"] == "locked"
        assert abs(snap["change_us"]) < 5
        assert snap["offset_us"] == pytest.approx(3000, abs=5)

    def test_free_running_client_warns(self):
        # 25 ppm off: ~0.75 µs per 30 ms frame, 750 µs per 30 s heartbeat.
        tr = fl.FrameSyncLiveTracker()
        period = P30 * (1 + 25e-6)
        events = _run(tr, lambda t: 0.0, client_period=period)
        assert events and events[0][1] == "drifted"
        assert events[0][0] <= 4
        snap = tr.snapshot()["cli"]
        assert snap["state"] == "drifted"
        assert snap["drift_us_per_s"] == pytest.approx(25, rel=0.2)

    def test_drift_beyond_half_frame_is_followed(self):
        """Unwrapping: a client walking past ±half a frame keeps accumulating."""
        tr = fl.FrameSyncLiveTracker()
        thr = fl.thresholds({"framesync_live_drift_warn_us": 1e9})   # never warn
        _run(tr, lambda t: (t - 1003) * (5e6 / 30), steps=8, thr=thr)  # 5 ms/heartbeat
        assert tr.snapshot()["cli"]["change_us"] == pytest.approx(7 * 5_000, rel=0.02)

    def test_wrong_fps_warns_on_period(self):
        tr = fl.FrameSyncLiveTracker()
        events = _run(tr, lambda t: 0.0, client_period=1e9 / 25, steps=4)
        assert [k for _, k in events] == ["drifted"]

    def test_relock_after_step_recovers(self):
        tr = fl.FrameSyncLiveTracker()

        def phase(t):      # locked, jumps 3 ms between heartbeats 2 and 3, holds
            return 1e6 if t < 1065 else 4e6
        events = _run(tr, phase, steps=10)
        assert [k for _, k in events] == ["drifted", "relocked"]
        assert tr.snapshot()["cli"]["state"] == "locked"
        assert tr.snapshot()["cli"]["change_us"] == 0

    def test_steady_slow_drift_is_not_called_relocked(self):
        """1.4 µs/s, the dual camera rig's client (2026-12-11): warns once
        past 1 ms and stays drifted, instead of "locked again" 30 s later."""
        tr = fl.FrameSyncLiveTracker()
        events = _run(tr, lambda t: (t - 1003) * 1.4e3, steps=40)
        assert [k for _, k in events] == ["drifted"]
        assert tr.snapshot()["cli"]["state"] == "drifted"

    def test_same_heartbeat_counted_once(self):
        tr = fl.FrameSyncLiveTracker()
        thr = fl.thresholds({})
        clocks = {"srv": _clock(1000, P30, mode="server"), "cli": _clock(1003, P30, 1e6)}
        hb = {"srv": 1000, "cli": 1003}
        for _ in range(5):
            tr.update("s", clocks, hb, thr)
        assert len(tr._pairs["s"]["cli"].history) == 1

    def test_no_server_no_events(self):
        tr = fl.FrameSyncLiveTracker()
        clocks = {"cli": _clock(1000, P30)}
        assert tr.update("s", clocks, {"cli": 1000}, fl.thresholds({})) == []

    def test_forget_returns_drifted(self):
        tr = fl.FrameSyncLiveTracker()
        _run(tr, lambda t: 0.0, client_period=P30 * (1 + 50e-6))
        assert tr.forget("s", set()) == ["cli"]
        assert tr.snapshot() == {}

    def test_thresholds_overlay(self):
        thr = fl.thresholds({"framesync_live_drift_warn_us": 250, "other": 1})
        assert thr["framesync_live_drift_warn_us"] == 250.0
        assert "other" not in thr


class TestRecordingHook:
    def _manager(self, health, start_at=0.0):
        mgr = SimpleNamespace()
        mgr.facade = MagicMock()
        mgr.facade.get_config.return_value = {"recording": {}}
        mgr.facade.get_module_health.side_effect = lambda m: health[m]
        mgr.framesync_live = fl.FrameSyncLiveTracker()
        mgr.handle_recording_health_status = MagicMock()
        mgr._log_session_event = MagicMock()
        session = SimpleNamespace(
            modules=list(health), recording_start_at=start_at,
            module_stop_states={m: "recording" for m in health})
        return mgr, session

    def test_drifting_client_raises_warning(self):
        from src.controller import recording
        fn = _find_owner(recording)._check_framesync_live
        import time as _time
        health = {}
        mgr, session = self._manager(health)
        period = P30 * (1 + 40e-6)
        for i in range(6):
            t = _time.time() - 60 + i * 0.001   # fresh heartbeats
            health["srv"] = {"status": "online", "timestamp": t,
                             "frame_clock": _clock(1000 + 30 * i, P30, mode="server")}
            health["cli"] = {"status": "online", "timestamp": t + 0.0005,
                             "frame_clock": _clock(1003 + 30 * i, period)}
            session.modules = list(health)
            session.module_stop_states = {m: "recording" for m in health}
            fn(mgr, "s", session)
        calls = mgr.handle_recording_health_status.call_args_list
        assert calls and calls[0].args[:2] == ("cli", "unhealthy")
        assert calls[0].kwargs["source"] == "framesync"

    def test_settle_period_skips_early_heartbeats(self):
        from src.controller import recording
        fn = _find_owner(recording)._check_framesync_live
        import time as _time
        now = _time.time()
        health = {"srv": {"status": "online", "timestamp": now,
                          "frame_clock": _clock(1000, P30, mode="server")},
                  "cli": {"status": "online", "timestamp": now,
                          "frame_clock": _clock(1003, P30)}}
        mgr, session = self._manager(health, start_at=now - 5)
        fn(mgr, "s", session)
        assert mgr.framesync_live.snapshot() == {}


def _find_owner(module):
    for v in vars(module).values():
        if isinstance(v, type) and hasattr(v, "_check_framesync_live"):
            return v
    raise AssertionError("no class with _check_framesync_live")


class TestSyncOverview:
    def test_phase_and_lock_fields(self):
        srv = _clock(1000, P30, mode="server")
        cli = _clock(1010, P30, phase=2.5e6)
        view = so.framesync_view(
            {"srv": {"online": True, "camera": {"sync_mode": "server"}},
             "cli": {"online": True, "camera": {"sync_mode": "client"}}},
            "srv", [],
            frame_clocks={"srv": srv, "cli": cli},
            live_lock={"cli": {"state": "locked"}})
        row = view["cameras"]["cli"]
        assert row["phase"]["offset_us"] == pytest.approx(2500, abs=5)
        assert row["phase"]["server"] == "srv"
        assert row["lock"] == {"state": "locked"}
        assert "offset_us" not in view["cameras"]["srv"]["phase"]

    def test_no_clocks_is_none(self):
        view = so.framesync_view({"a": {"online": True, "camera": {}}}, None, [])
        assert view["cameras"]["a"]["phase"] is None
        assert view["cameras"]["a"]["lock"] is None
