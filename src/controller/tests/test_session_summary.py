"""Tests for src/controller/session_summary.py (session_summary.txt)."""

import json
import os
import time

from src.controller import framesync_check as fc
from src.controller import session_summary as ss
from src.controller.tests.test_framesync_check import _write_camera, _write_health


def _events(session_dir, start="2026-09-03T10:00:00Z", stop="2026-09-03T10:10:02Z"):
    with open(os.path.join(session_dir, "session_events.log"), "w") as f:
        f.write(f"{start} [INFO    ] Session created — modules: a\n")
        f.write(f"{start} [INFO    ] Session started — modules: a\n")
        f.write(f"{stop} [INFO    ] Session stopped — all modules confirmed\n")


def _group(day_dir, name, group):
    p = os.path.join(day_dir, name, "config.json")
    os.makedirs(os.path.dirname(p), exist_ok=True)
    cfg = {}
    if os.path.exists(p):
        with open(p) as f:
            cfg = json.load(f)
    cfg["module"] = {"name": name, "group": group}
    with open(p, "w") as f:
        json.dump(cfg, f)


def _synced_session(tmp_path, *, client_jitter=200, dropped_at=()):
    sd = tmp_path / "exp1"
    dd = str(sd / "20260903")
    _write_camera(dd, "cam_s", jitter_ns=200, sync_mode="server")
    _write_camera(dd, "cam_c1", jitter_ns=client_jitter, sync_mode="client",
                  dropped_at=dropped_at)
    _write_camera(dd, "cam_c2", jitter_ns=200, sync_mode="client")
    for n in ("cam_s", "cam_c1", "cam_c2"):
        _write_health(dd, n)
        _group(dd, n, "camera")
    os.makedirs(os.path.join(dd, "mic_1"))
    _group(dd, "mic_1", "microphone")
    _events(str(sd))
    return str(sd)


def test_green_synced_session_reads_as_one_paragraph(tmp_path):
    sd = _synced_session(tmp_path)
    text = ss.build_summary(sd, fc.check_session(sd, session_name="exp1"))
    lines = text.splitlines()
    assert lines[0] == "Session exp1: OK, no problems found."
    assert lines[1].startswith("4 modules (cam_c1 camera, cam_c2 camera, cam_s camera, "
                               "mic_1 microphone)"
                               " recorded for 10 min 2 s (2026-09-03 10:00:00 to"
                               " 10:10:02 UTC), producing ")
    assert "Frame sync was on (server: cam_s; clients: cam_c1, cam_c2): " \
           "every frame matched within" in text
    assert "no dropped frames" in text
    assert "Module clocks (PTP) stayed within" in text
    assert "Issues:" not in text
    assert len(lines) <= 7


def test_problems_are_listed_and_counted(tmp_path):
    sd = _synced_session(tmp_path, dropped_at=range(0, 6000, 20))
    v = fc.check_session(sd, session_name="exp1")
    assert v["status"] == "red"
    text = ss.build_summary(sd, v)
    assert text.startswith("Session exp1: PROBLEM, see the ")
    assert "dropped frames (" in text
    assert "\nIssues:\n- 20260903: cam_c1:" in text


def test_frame_sync_off(tmp_path):
    sd = tmp_path / "s"
    dd = str(sd / "20260903")
    _write_camera(dd, "cam_a", sync_mode="none")
    _write_health(dd, "cam_a")
    text = ss.build_summary(str(sd), fc.check_session(str(sd), session_name="s"))
    assert "Frame sync was off (1 camera, aligned by their PTP timestamps only)" in text
    # no events log -> duration from the camera span, no clock times
    assert "recorded for 3 min 20 s, producing" in text


def test_single_synced_camera_says_nothing_to_compare(tmp_path):
    sd = tmp_path / "s"
    dd = str(sd / "20260903")
    _write_camera(dd, "cam_a", sync_mode="server")
    _write_health(dd, "cam_a")
    text = ss.build_summary(str(sd), fc.check_session(str(sd), session_name="s"))
    assert "Frame sync was on (server: cam_a), but only one synced camera" in text


def test_many_modules_are_counted_by_type(tmp_path):
    sd = tmp_path / "hab"
    dd = str(sd / "20260903")
    for i in range(10):
        _group(dd, f"B{i}", "habitat_camera")
    for i in range(3):
        _group(dd, f"M{i}", "microphone")
    v = {"status": "skipped", "scope": "session", "session_name": "hab",
         "reasons": ["no camera streams"], "days": {}}
    text = ss.build_summary(str(sd), v)
    assert "13 modules (10 camera, 3 microphone)" in text
    assert "no camera data to check" in text


def test_formatters():
    assert ss.fmt_us(4.2) == "4.2 µs"
    assert ss.fmt_us(412.4) == "412 µs"
    assert ss.fmt_us(1250) == "1.2 ms"
    assert ss.fmt_bytes(3_400_000_000) == "3.4 GB"
    assert ss.fmt_duration(602) == "10 min 2 s"
    assert ss.fmt_duration(7260) == "2 h 1 min"


def test_session_rollup_carries_sync_mode(tmp_path):
    sd = _synced_session(tmp_path)
    v = fc.check_session(sd, session_name="exp1")
    # was always "none" at session scope; now the days' mode
    assert v["sync_mode"] in ("server", "client")
    assert v["phase_lock_evaluated"] is True


def test_worker_writes_summary_and_stores_it(tmp_path):
    sd = _synced_session(tmp_path)
    results = []
    w = fc.SyncCheckWorker(share_path=str(tmp_path),
                           on_result=lambda *a: results.append(a))
    w.submit({"session_name": "exp1", "scope": "session"})
    deadline = time.time() + 10
    while not results and time.time() < deadline:
        time.sleep(0.05)
    verdict = results[0][3]
    with open(os.path.join(sd, ss.SUMMARY_FILENAME), encoding="utf-8") as f:
        on_disk = f.read()
    assert verdict["summary"] == on_disk
    assert on_disk.startswith("Session exp1: OK")
