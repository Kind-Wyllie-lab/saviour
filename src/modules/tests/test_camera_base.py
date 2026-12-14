"""
Tests for src/modules/camera_base.py.

CameraBase.__init__ talks to real Picamera2 hardware, so every test here
constructs via CameraBase.__new__(CameraBase) (bypassing __init__ entirely,
same pattern as test_export.py's Export.__new__(Export)) and sets only the
attributes the method under test actually reads.

Covers the pure/near-pure helpers (sensor-mode enrichment, timestamp
maths, grayscale conversion using real cv2/numpy) and the
streaming/autofocus command handlers with picam2/facade/communication
mocked. The per-frame hot path (_frame_precallback, _stream_post_callback),
_configure_camera, and the recording/CSV-flush-thread machinery are
deliberately out of scope -- they need a real or deeply-faked
MappedArray/Picamera2 pipeline rather than distinct branching logic.
"""

import logging
import os
import time
from unittest.mock import MagicMock, patch

import numpy as np
import pytest

from src.modules.camera_base import CameraBase, _FrameShim, _ir_filter_removed
from src.modules.crop_geometry import default_crop
from src.shared.ratelimit_log import RateLimitedLogger


def _make_camera(**attrs) -> CameraBase:
    cam = CameraBase.__new__(CameraBase)
    cam.logger = MagicMock()
    # Hot-path failure logs go through this coalescing wrapper (see
    # RateLimitedLogger); it forwards to cam.logger.log(level, msg).
    cam._rl_log = RateLimitedLogger(cam.logger)
    for key, value in attrs.items():
        setattr(cam, key, value)
    return cam


# ---------------------------------------------------------------------------
# Tier A: pure / near-pure helpers
# ---------------------------------------------------------------------------

class TestGetSensorModes:
    def test_no_sensor_modes_returns_empty_list(self):
        cam = _make_camera(sensor_modes=[])
        assert cam.get_sensor_modes() == {"sensor_modes": []}

    def test_labels_full_and_partial_fov_modes(self):
        modes = [
            {"crop_limits": (0, 0, 100, 100), "size": (1920, 1080), "fps": 30.0,
             "bit_depth": 10, "format": "SBGGR10"},
            {"crop_limits": (0, 0, 50, 100), "size": (1280, 720), "fps": 60.0,
             "bit_depth": 10, "format": "SBGGR10"},
        ]
        cam = _make_camera(
            sensor_modes=modes, sensor_model="imx708_noir", has_autofocus=True,
            ir_filter_removed=True,
        )

        result = cam.get_sensor_modes()

        assert result["sensor_model"] == "imx708_noir"
        assert result["has_autofocus"] is True
        assert result["ir_filter_removed"] is True
        full, partial = result["sensor_modes"]
        assert full["label"].endswith("Full FoV")
        assert partial["label"] == "Mode 1: 1280×720 @ 60fps — Partial FoV (50%)"
        assert (full["fov_pct"], partial["fov_pct"]) == (100, 50)
        assert result["pixel_array"] == []


class TestGetWallMonoOffsetNs:
    def test_computes_and_caches_within_threshold(self):
        cam = _make_camera()
        with patch("src.modules.camera_base.time.monotonic", return_value=100.0), \
             patch("src.modules.camera_base.time.time", return_value=1_000.0):
            first = cam._get_wall_mono_offset_ns()
        assert first == int((1_000.0 - 100.0) * 1e9)

        # Still within the 0.01s recompute threshold -- and time.time() is
        # deliberately given a different value to prove the cache is used,
        # not recomputed.
        with patch("src.modules.camera_base.time.monotonic", return_value=100.005), \
             patch("src.modules.camera_base.time.time", return_value=9_999.0):
            second = cam._get_wall_mono_offset_ns()
        assert second == first

    def test_recomputes_after_threshold_elapses(self):
        cam = _make_camera()
        with patch("src.modules.camera_base.time.monotonic", return_value=100.0), \
             patch("src.modules.camera_base.time.time", return_value=1_000.0):
            cam._get_wall_mono_offset_ns()

        with patch("src.modules.camera_base.time.monotonic", return_value=100.5), \
             patch("src.modules.camera_base.time.time", return_value=1_100.5):
            updated = cam._get_wall_mono_offset_ns()
        assert updated == int((1_100.5 - 100.5) * 1e9)


class TestGetFrameTimestamp:
    def test_prefers_sensor_timestamp_with_wall_mono_offset(self):
        cam = _make_camera()
        cam._get_wall_mono_offset_ns = lambda: 500
        result = cam._get_frame_timestamp({"SensorTimestamp": 1000})
        assert result == 1500

    def test_falls_back_to_frame_wall_clock(self):
        cam = _make_camera()
        result = cam._get_frame_timestamp({"FrameWallClock": 42})
        assert result == 42

    def test_returns_none_when_neither_field_present(self):
        cam = _make_camera()
        assert cam._get_frame_timestamp({}) is None

    def test_returns_none_and_logs_on_exception(self):
        cam = _make_camera()
        bad_metadata = MagicMock()
        bad_metadata.get.side_effect = RuntimeError("boom")
        assert cam._get_frame_timestamp(bad_metadata) is None
        # Routed through the rate-limited wrapper -> logger.log(ERROR, ...)
        cam.logger.log.assert_called_once()
        assert cam.logger.log.call_args[0][0] == logging.ERROR


class TestApplyGrayscale:
    def test_converts_colour_array_to_equal_channels_in_place(self):
        cam = _make_camera()
        arr = np.zeros((4, 4, 3), dtype=np.uint8)
        arr[..., 0] = 10   # B
        arr[..., 1] = 200  # G
        arr[..., 2] = 50   # R
        shim = _FrameShim(arr)

        cam._apply_grayscale(shim)

        # After a real grayscale round-trip all three channels must be equal,
        # and the operation must have happened in-place on the same array.
        assert np.array_equal(shim.array[..., 0], shim.array[..., 1])
        assert np.array_equal(shim.array[..., 1], shim.array[..., 2])
        assert shim.array is arr


class TestPreviewFpsLabel:
    """The preview overlay says what the preview runs at when it's throttled
    (cameras over 35 fps), not only the camera's rate."""

    def test_unthrottled_shows_camera_rate(self):
        cam = _make_camera()
        cam._stream_interval_s = 0.0
        cam._preview_actual_fps = 25.0
        assert cam._preview_fps_label() == "25.0fps"

    def test_throttled_shows_preview_then_camera_rate(self):
        cam = _make_camera()
        cam._stream_interval_s = 1 / 24
        cam._preview_actual_fps = 60.0
        for _ in range(50):
            cam._note_preview_encode(1 / 24)
        assert cam._preview_fps_label() == "24fps (cam 60.0)"

    def test_long_gap_restarts_average(self):
        cam = _make_camera()
        cam._stream_interval_s = 1 / 24
        cam._preview_actual_fps = 60.0
        cam._note_preview_encode(1 / 24)
        cam._note_preview_encode(5.0)
        assert cam._preview_fps_label() == "60.0fps"

    def test_no_camera_rate_no_label(self):
        cam = _make_camera()
        cam._preview_actual_fps = None
        assert cam._preview_fps_label() is None


class TestApplyFramerate:
    def test_draws_top_right_in_cyan(self):
        cam = _make_camera()
        arr = np.zeros((600, 800, 3), dtype=np.uint8)

        cam._apply_framerate(arr, "24.8")

        # Top-right corner (current placement) has drawn pixels; the old
        # bottom-center placement does not.
        top_right = arr[:80, 600:800]
        bottom_center = arr[480:600, 300:500]
        assert np.any(top_right != 0)
        assert np.all(bottom_center == 0)

        # Colour is BGR cyan (255, 255, 0). At this small font scale, stroke
        # rasterization gives partial-intensity edge pixels rather than flat
        # 255s, so check the B==G, R==0 relationship the blend preserves
        # (green would have B far below G) instead of an exact match, and
        # that at least one pixel reaches near-full brightness.
        drawn_pixels = arr[np.any(arr != 0, axis=2)]
        assert np.array_equal(drawn_pixels[:, 0], drawn_pixels[:, 1])
        assert np.all(drawn_pixels[:, 2] == 0)
        assert drawn_pixels[:, 0].max() > 200


class TestCacheFrameConfig:
    def test_reads_config_and_facade_module_name(self):
        cam = _make_camera(
            config=MagicMock(),
            facade=MagicMock(),
            _rotation=90,
        )
        cam.config.get.side_effect = lambda key, default=None: {
            "camera.monochrome": True,
            "camera.overlay_timestamp": False,
        }.get(key, default)
        cam.facade.get_module_name.return_value = "camera1"

        cam._cache_frame_config()

        assert cam._cb_monochrome is True
        assert cam._cb_overlay_timestamp is False
        assert cam._cb_rotation == 90
        assert cam._cb_module_name == "camera1"
        assert cam._cb_flip_code is None
        assert cam._ts_layout_main is None
        assert cam._ts_layout_lores is None

    def test_module_name_none_without_a_facade_attribute(self):
        cam = _make_camera(config=MagicMock())
        cam.config.get.return_value = False

        cam._cache_frame_config()

        assert cam._cb_module_name is None


# ---------------------------------------------------------------------------
# Tier B: command handlers -- picam2 / facade / communication mocked
# ---------------------------------------------------------------------------

class TestTriggerAutofocus:
    def test_camera_without_autofocus_returns_error(self):
        cam = _make_camera(has_autofocus=False)
        result = cam.trigger_autofocus()
        assert result == {
            "result": "error", "output": "Camera does not support autofocus"
        }

    def test_camera_not_started_returns_error(self):
        cam = _make_camera(has_autofocus=True, picam2=MagicMock(started=False))
        result = cam.trigger_autofocus()
        assert result["result"] == "error"

    def test_success_sets_autofocus_controls(self):
        picam2 = MagicMock(started=True)
        cam = _make_camera(has_autofocus=True, picam2=picam2)

        result = cam.trigger_autofocus()

        assert result == {"result": "success"}
        picam2.set_controls.assert_called_once_with({"AfMode": 1, "AfTrigger": 0})

    def test_exception_from_picam2_is_caught(self):
        picam2 = MagicMock(started=True)
        picam2.set_controls.side_effect = RuntimeError("focus motor stuck")
        cam = _make_camera(has_autofocus=True, picam2=picam2)

        result = cam.trigger_autofocus()

        assert result["result"] == "error"
        assert "focus motor stuck" in result["output"]


class TestStartStreaming:
    def test_already_streaming_returns_false(self):
        cam = _make_camera(is_streaming=True)
        assert cam.start_streaming() is False

    def test_success_starts_camera_and_reports_status(self):
        picam2 = MagicMock(started=True)
        monitor_stream = MagicMock()
        monitor_stream.start.return_value = True
        cam = _make_camera(
            is_streaming=False, picam2=picam2, monitor_stream=monitor_stream,
            communication=MagicMock(), network=MagicMock(ip="10.0.0.5"),
        )

        result = cam.start_streaming()

        assert result is True
        assert cam.is_streaming is True
        monitor_stream.start.assert_called_once_with(8080)
        cam.communication.send_status.assert_called_once()

    def test_monitor_stream_failure_returns_false(self):
        picam2 = MagicMock(started=True)
        monitor_stream = MagicMock()
        monitor_stream.start.return_value = False
        cam = _make_camera(
            is_streaming=False, picam2=picam2, monitor_stream=monitor_stream,
            communication=MagicMock(), network=MagicMock(ip="10.0.0.5"),
        )

        result = cam.start_streaming()

        assert result is False
        assert cam.is_streaming is False

    def test_exception_reports_failure_status(self):
        picam2 = MagicMock(started=True)
        monitor_stream = MagicMock()
        monitor_stream.start.side_effect = RuntimeError("port in use")
        cam = _make_camera(
            is_streaming=False, picam2=picam2, monitor_stream=monitor_stream,
            communication=MagicMock(), network=MagicMock(ip="10.0.0.5"),
        )

        result = cam.start_streaming()

        assert result is False
        cam.communication.send_status.assert_called_once()
        sent = cam.communication.send_status.call_args[0][0]
        assert sent["type"] == "streaming_start_failed"


class TestStopStreaming:
    def test_not_streaming_returns_false(self):
        cam = _make_camera(is_streaming=False)
        assert cam.stop_streaming() is False

    def test_success_stops_and_reports_status(self):
        monitor_stream = MagicMock()
        cam = _make_camera(
            is_streaming=True, monitor_stream=monitor_stream, communication=MagicMock()
        )

        result = cam.stop_streaming()

        assert result is True
        assert cam.is_streaming is False
        monitor_stream.stop.assert_called_once()
        cam.communication.send_status.assert_called_once_with({
            "type": "streaming_stopped", "status": "success",
            "message": "Streaming stopped successfully",
        })

    def test_exception_reports_error_status(self):
        monitor_stream = MagicMock()
        monitor_stream.stop.side_effect = RuntimeError("stream already gone")
        cam = _make_camera(
            is_streaming=True, monitor_stream=monitor_stream, communication=MagicMock()
        )

        result = cam.stop_streaming()

        assert result is False
        assert cam.communication.send_status.call_args[0][0]["status"] == "error"


class TestGetHealthOverrideIsUnreachable:
    """CameraBase.get_health() calls super().get_health(), but Module (its
    only base class) never defines get_health() -- the real health command
    dispatch goes straight to self.health.get_health() instead (see
    Module.command_callbacks and Facade.get_health()), never through this
    override. So the wall_mono_offset_s field this method claims to add is
    never actually produced by any real call path -- calling it directly
    raises, which is what this documents rather than a passing "it works"
    test that would misrepresent that."""

    def test_raises_because_super_has_no_get_health(self):
        cam = _make_camera()
        with pytest.raises(AttributeError):
            cam.get_health()


class TestExposureSampling:
    """CameraBase._maybe_sample_exposure -- the coarse over/under-exposure
    data-quality indicator (pure numpy on a frame array + a throttle)."""

    def _cam(self, **cfg):
        defaults = {
            "camera.exposure_check_interval_s": 1.0,
            "camera.exposure_clip_high": 250,
            "camera.exposure_clip_low": 5,
            "camera.exposure_warn_pct": 5.0,
        }
        defaults.update(cfg)
        config = MagicMock()
        config.get.side_effect = lambda k, d=None: defaults.get(k, d)
        import collections
        return _make_camera(
            config=config,
            _exposure_sample_history=collections.deque(maxlen=3),
            _exposure_over_pct=0.0, _exposure_under_pct=0.0,
            _exposure_last_sample_s=0.0, _exposure_warned=False,
        )

    def test_all_white_frame_reads_as_overexposed(self):
        cam = self._cam()
        white = np.full((80, 80, 3), 255, dtype=np.uint8)
        with patch("src.modules.camera_base.time.monotonic", return_value=10.0):
            cam._maybe_sample_exposure(white)
        assert cam._exposure_over_pct == 100.0
        assert cam._exposure_under_pct == 0.0
        cam.logger.warning.assert_called_once()
        assert cam._exposure_warned is True

    def test_all_black_frame_reads_as_underexposed(self):
        cam = self._cam()
        black = np.zeros((80, 80, 3), dtype=np.uint8)
        with patch("src.modules.camera_base.time.monotonic", return_value=10.0):
            cam._maybe_sample_exposure(black)
        assert cam._exposure_under_pct == 100.0
        assert cam._exposure_over_pct == 0.0

    @staticmethod
    def _spread():
        # A well-exposed scene: greys from 20 to 230 across the frame.
        row = np.linspace(20, 230, 80).astype(np.uint8)
        return np.repeat(np.tile(row, (80, 1))[:, :, None], 3, axis=2)

    def test_white_arena_with_dark_rat_does_not_warn(self):
        # 90 % clipped white (the arena), the rest spread 10-200 (the rat).
        cam = self._cam()
        frame = np.full((80, 80, 3), 255, dtype=np.uint8)
        frame[:24, :24] = np.linspace(10, 200, 24).astype(np.uint8)[None, :, None]
        with patch("src.modules.camera_base.time.monotonic", return_value=10.0):
            cam._maybe_sample_exposure(frame)
        assert cam._exposure_over_pct > 80
        assert cam._exposure_verdict == "ok"
        cam.logger.warning.assert_not_called()

    def test_flat_grey_frame_is_low_contrast(self):
        cam = self._cam()
        with patch("src.modules.camera_base.time.monotonic", return_value=10.0):
            cam._maybe_sample_exposure(np.full((80, 80, 3), 128, dtype=np.uint8))
        assert cam._exposure_verdict == "low_contrast"

    def test_well_exposed_frame_does_not_warn(self):
        cam = self._cam()
        mid = self._spread()
        with patch("src.modules.camera_base.time.monotonic", return_value=10.0):
            cam._maybe_sample_exposure(mid)
        assert cam._exposure_over_pct == 0.0
        assert cam._exposure_under_pct == 0.0
        cam.logger.warning.assert_not_called()

    def test_throttled_to_the_interval(self):
        cam = self._cam()
        white = np.full((80, 80, 3), 255, dtype=np.uint8)
        with patch("src.modules.camera_base.time.monotonic", return_value=10.0):
            cam._maybe_sample_exposure(white)
        # 0.5s later -- inside the 1s interval, skipped
        black = np.zeros((80, 80, 3), dtype=np.uint8)
        with patch("src.modules.camera_base.time.monotonic", return_value=10.5):
            cam._maybe_sample_exposure(black)
        assert cam._exposure_over_pct == 100.0  # unchanged, second call skipped
        with patch("src.modules.camera_base.time.monotonic", return_value=11.1):
            cam._maybe_sample_exposure(black)
        assert cam._exposure_over_pct < 100.0  # now rolled the black sample in

    def test_recovery_logs_once(self):
        cam = self._cam()
        white = np.full((80, 80, 3), 255, dtype=np.uint8)
        mid = self._spread()
        for t, frame in [(10.0, white), (11.1, mid), (12.2, mid), (13.3, mid)]:
            with patch("src.modules.camera_base.time.monotonic", return_value=t):
                cam._maybe_sample_exposure(frame)
        assert cam._exposure_warned is False
        cam.logger.info.assert_called_with("Exposure back within range")


# ---------------------------------------------------------------------------
# Missing/dead camera hardware: __init__'s Picamera2() probe (see the try/
# except around it) sets picam2=None + hardware_fault instead of letting the
# exception crash module startup. These tests don't exercise that probe
# itself (out of scope per this file's docstring -- it needs a real or
# deeply-faked Picamera2), only the downstream guards that make picam2=None
# a safe, well-explained state rather than a latent AttributeError.
# ---------------------------------------------------------------------------

_NO_SENSOR = "No camera sensor detected: boom"


class TestCheckPicam:
    def test_no_camera_reports_fault_reason(self):
        cam = _make_camera(picam2=None, hardware_fault=_NO_SENSOR)
        ok, message = cam._check_picam()
        assert ok is False
        assert message == _NO_SENSOR

    def test_no_camera_falls_back_to_generic_message(self):
        # hardware_fault unset (e.g. attribute never set on an old instance) --
        # still reports something, not a crash from the `or` falling through.
        cam = _make_camera(picam2=None, hardware_fault=None)
        ok, message = cam._check_picam()
        assert ok is False
        assert message == "No camera hardware detected"

    def test_camera_present_reports_sensor_model(self):
        cam = _make_camera(
            picam2=MagicMock(), hardware_fault=None, sensor_model="imx708",
        )
        ok, message = cam._check_picam()
        assert ok is True
        assert message == "imx708 present"


class TestCaptureCadence:
    """_record_cadence_sample / _capture_cadence_status / _check_capture_cadence
    and the broadened _check_recording_alive (see camera_base)."""

    def _cam(self, fps=30, overrides=None):
        defaults = {
            "recording._cadence_window_secs": 10.0,
            "recording._cadence_min_samples": 30,
            "recording._cadence_rate_cv_warn": 0.08,
            "recording._cadence_dropped_frac_warn": 0.005,
            "recording._cadence_fps_floor_frac": 0.8,
            "recording._health_check_camera_silence_secs": 5.0,
        }
        defaults.update(overrides or {})
        cfg = MagicMock()
        cfg.get.side_effect = lambda k, d=None: defaults.get(k, d)
        return _make_camera(
            picam2=MagicMock(), fps=fps, config=cfg,
            _cadence_window=__import__("collections").deque(),
            _cadence_dropped=0,
            _last_frame_wall_time=None,
        )

    def _fill(self, cam, n, delta_ms, dropped=0):
        import time as _t
        base = _t.monotonic()
        for i in range(n):
            cam._cadence_window.append((base + i * (delta_ms / 1000.0),
                                        float(delta_ms), int(dropped)))

    def test_insufficient_until_min_samples(self):
        cam = self._cam()
        self._fill(cam, 10, 33.3)
        level, detail, stats = cam._capture_cadence_status()
        assert level == "insufficient"
        assert stats == {}

    def test_steady_stream_is_ok(self):
        cam = self._cam(fps=30)
        self._fill(cam, 90, 33.3)
        level, detail, stats = cam._capture_cadence_status()
        assert level == "ok"
        assert stats["measured_fps"] == pytest.approx(30, abs=1.0)
        assert stats["rate_cv"] < 0.08

    def test_high_drop_fraction_warns(self):
        cam = self._cam(fps=30)
        # 80 clean frames + 10 each preceded by 1 dropped frame
        self._fill(cam, 80, 33.3, dropped=0)
        self._fill(cam, 10, 66.6, dropped=1)
        level, detail, _ = cam._capture_cadence_status()
        assert level == "warn"
        assert "dropped" in detail
        assert "infer_every_n" in detail  # remediation hint present

    def test_jittery_cadence_warns_on_cv(self):
        cam = self._cam(fps=30)
        import collections
        w = collections.deque()
        t = 0.0
        for i in range(90):
            d = 20.0 if i % 2 else 46.0     # alternating -> high CV, ~mean 33
            t += d / 1000.0
            w.append((t, d, 0))
        cam._cadence_window = w
        level, detail, stats = cam._capture_cadence_status()
        assert level == "warn"
        assert stats["rate_cv"] > 0.08

    def test_measured_fps_below_floor_warns(self):
        cam = self._cam(fps=30)
        self._fill(cam, 60, 50.0)          # ~20 fps, target 30, floor 0.8*30=24
        level, detail, _ = cam._capture_cadence_status()
        assert level == "warn"
        assert "vs target 30" in detail

    def test_check_capture_cadence_never_blocks(self):
        cam = self._cam(fps=30)
        self._fill(cam, 60, 50.0)          # a clear warn condition
        ok, message = cam._check_capture_cadence()
        assert ok is True                  # advisory only
        assert "unstable capture" in message

    def test_check_capture_cadence_no_camera(self):
        cam = self._cam()
        cam.picam2 = None
        assert cam._check_capture_cadence() == (True, "no camera")

    def test_record_cadence_sample_prunes_old(self):
        cam = self._cam(overrides={"recording._cadence_window_secs": 1.0})
        # old entry way outside the 1 s window
        cam._cadence_window.append((0.0, 33.3, 0))
        cam._record_cadence_sample(33.3, 0)
        assert len(cam._cadence_window) == 1   # the stale one was pruned

    def test_dropped_count_follows_window(self):
        cam = self._cam(overrides={"recording._cadence_window_secs": 1.0})
        cam._cadence_window.append((0.0, 66.6, 2))   # stale, will be pruned
        cam._cadence_dropped = 2
        cam._record_cadence_sample(33.3, 0)
        cam._record_cadence_sample(66.6, 1)
        assert cam._cadence_dropped == 1

    def test_drop_overlay_only_when_dropped(self):
        import numpy as np
        cam = self._cam()
        cam._exposure_verdict = "ok"
        for _ in range(5):
            cam._record_cadence_sample(33.3, 0)
        frame = np.zeros((120, 320, 3), np.uint8)
        cam._ts_layout_lores = None
        cam._ts_layout_main = None
        cam._apply_drop_overlay(frame)
        assert not frame.any()                       # at rest: nothing drawn
        cam._record_cadence_sample(66.6, 1)
        cam._apply_drop_overlay(frame)
        assert frame[:30].any() and not frame[30:].any()   # top line
        cam._exposure_verdict = "over"               # moves below that badge
        frame[:] = 0
        cam._apply_drop_overlay(frame)
        assert frame[30:].any()

    def test_warnings_go_under_a_top_timestamp(self):
        import numpy as np
        cam = self._cam()
        cam._ts_layout_main = None
        # (size, view_h, view_w, len, k, bottom, scale, thick, tw, th, pad, x, y)
        cam._ts_layout_lores = ("medium", 360, 640, 40, 0, False,
                                0.7, 1, 450, 16, 4, 95, 20)
        frame = np.zeros((360, 640, 3), np.uint8)
        assert cam._warning_baseline(frame, 0) == 42
        assert cam._warning_baseline(frame, 1) == 64
        other = np.zeros((480, 640, 3), np.uint8)   # cache for another size
        assert cam._warning_baseline(other, 0) == 22

    def test_recording_alive_silence_still_fails(self):
        cam = self._cam()
        cam._last_frame_wall_time = __import__("time").time() - 30
        ok, detail = cam._check_recording_alive()
        assert ok is False
        assert "no frames" in detail

    def test_recording_alive_ok_when_frames_flow_and_cadence_ok(self):
        cam = self._cam(fps=30)
        cam._last_frame_wall_time = __import__("time").time()
        self._fill(cam, 90, 33.3)
        assert cam._check_recording_alive() == (True, None)

    def test_recording_alive_fails_on_sustained_drops(self):
        cam = self._cam(fps=30)
        cam._last_frame_wall_time = __import__("time").time()
        self._fill(cam, 60, 50.0)          # ~20 fps -> cadence warn
        ok, detail = cam._check_recording_alive()
        assert ok is False
        assert "unstable capture" in detail


class TestStartNewRecordingNoHardware:
    def test_returns_false_and_reports_status_without_touching_picam2(self):
        # picam2=None on purpose -- if the guard didn't fire first, any of the
        # SplittableOutput/PyavOutput/_open_timestamp_csv calls below it would
        # raise on a None object.
        cam = _make_camera(picam2=None, hardware_fault=_NO_SENSOR, facade=MagicMock())
        result = cam._start_new_recording()
        assert result is False
        cam.facade.send_status.assert_called_once_with({
            "type": "recording_start_failed", "error": _NO_SENSOR,
        })


class TestStartNextRecordingSegmentNoHardware:
    def test_returns_false_without_touching_picam2(self):
        cam = _make_camera(picam2=None, hardware_fault="boom")
        assert cam._start_next_recording_segment() is False


class TestStartStreamingNoHardware:
    def test_returns_false_and_reports_status(self):
        cam = _make_camera(
            is_streaming=False, picam2=None, hardware_fault=_NO_SENSOR,
            communication=MagicMock(),
        )
        result = cam.start_streaming()
        assert result is False
        cam.communication.send_status.assert_called_once_with({
            "type": "streaming_start_failed", "status": "error", "error": _NO_SENSOR,
        })


class TestConfigureModuleSpecialNoHardware:
    def test_no_ops_cleanly_instead_of_raising(self):
        cam = _make_camera(picam2=None, hardware_fault="boom")
        # subclass hook, called first either way
        cam._configure_module_extra = MagicMock()
        cam.configure_module_special(["camera.fps"])  # must not raise
        cam._configure_module_extra.assert_called_once_with(["camera.fps"])


_FULL_FOV = (0, 0, 4056, 3040)
# IMX477 mode 2 as reproduced on hardware 2026-10-09: 4:3 mode, 16:9 output.
_MODE2 = {"crop_limits": _FULL_FOV, "size": (2028, 1520), "fps": 40.0}
_BAND_16_9 = default_crop(_FULL_FOV, 1920 / 1080)


class _FakeConfig:
    """Just enough of Config for the crop paths: dotted get, set_many
    (recording what changed), get_all."""

    def __init__(self, values=None):
        self.values = {"camera.width": 1920, "camera.height": 1080,
                       "camera.crop_rect": None, **(values or {})}
        self.set_many_calls = []

    def get(self, key, default=None):
        return self.values.get(key, default)

    def set_many(self, updates, persist=True):
        self.set_many_calls.append(dict(updates))
        changed = [k for k, v in updates.items() if self.values.get(k) != v]
        self.values.update(updates)
        return changed

    def get_all(self):
        return {"camera": {k.split(".", 1)[1]: v for k, v in self.values.items()}}


def _crop_cam(values=None, recording=False, streaming=True):
    cam = _make_camera(
        picam2=MagicMock(), is_streaming=streaming, mode=_MODE2,
        sensor_modes=[_MODE2], width=1920, height=1080,
        _crop_editing=False, _crop_editing_timer=None,
    )
    cam.config = _FakeConfig(values)
    cam.communication = MagicMock()
    cam._recording_active = lambda: recording
    return cam


def _sent(cam, type_):
    return [c.args[0] for c in cam.communication.send_status.call_args_list
            if c.args[0].get("type") == type_]


class TestTargetScalerCrop:
    def test_no_crop_is_the_default_centred_band_not_the_full_area(self):
        assert _crop_cam()._target_scaler_crop() == _BAND_16_9
        assert _BAND_16_9 != _FULL_FOV

    def test_legacy_whole_preview_crop_is_the_default_view(self):
        cam = _crop_cam({"camera.crop_rect": {
            "x": 0, "y": 0, "width": 640, "height": 360,
            "preview_width": 640, "preview_height": 360}})
        got = cam._target_scaler_crop()
        assert all(abs(a - b) <= 2 for a, b in zip(got, _BAND_16_9, strict=True))

    def test_a_crop_never_mismatches_the_output_aspect(self):
        # A square crop while the output is still 16:9 (e.g. resolution
        # edited by hand) is trimmed to 16:9, not stretched.
        cam = _crop_cam({"camera.crop_rect": {
            "v": 2, "x": 0.25, "y": 0.25, "width": 0.5, "height": 0.5 * 4056 / 3040}})
        x, y, w, h = cam._target_scaler_crop()
        assert abs(w / h - 1920 / 1080) < 0.01

    def test_none_without_sensor_modes(self):
        cam = _crop_cam()
        cam.mode, cam.sensor_modes = None, []
        assert cam._target_scaler_crop() is None


class TestConfigureModuleSpecialCrop:
    def _streaming_cam(self, crop=None):
        cam = _crop_cam({"camera.crop_rect": crop})
        cam.has_autofocus = False
        cam.fps = 30
        cam._configure_module_extra = MagicMock()
        cam._cache_frame_config = MagicMock()
        cam._ae_tuning_controls = lambda: {}
        return cam

    def test_clearing_crop_restores_the_default_view(self):
        """Regression (field report 2026-10): clear used to apply the full
        4:3 area, leaving a 16:9 output squashed."""
        cam = self._streaming_cam(crop=None)
        cam.configure_module_special(["camera.crop_rect"])
        applied = cam.picam2.set_controls.call_args[0][0]
        assert applied["ScalerCrop"] == _BAND_16_9

    def test_unrelated_key_change_does_not_touch_scaler_crop(self):
        cam = self._streaming_cam()
        cam.configure_module_special(["camera.fps"])
        applied = cam.picam2.set_controls.call_args[0][0]
        assert "ScalerCrop" not in applied


class TestSetCameraView:
    """View model v3: mode -> crop (sensor px) -> scale -> fps, saved together."""

    def test_full_view_at_half_scale(self):
        cam = _crop_cam()
        out = cam.set_camera_view(sensor_mode_index=0, crop_rect=None,
                                  output_scale=0.5, fps=30)
        assert out["result"] == "success"
        (updates,) = cam.config.set_many_calls
        assert updates["camera.crop_rect"] == {"v": 3, "full": True}
        # 2028x1520 mode at 50 %: 1014 -> 1024 (nearest x32), 4:3 -> 766
        assert (updates["camera.width"], updates["camera.height"]) == (1024, 766)
        assert updates["camera.output_scale"] == 0.5 and updates["camera.fps"] == 30
        (status,) = _sent(cam, "camera_crop_updated")
        assert status["width"] == 1024 and "config" in status

    def test_square_crop_in_sensor_pixels(self):
        cam = _crop_cam()
        cam.set_camera_view(crop_rect={"x": 1000, "y": 500, "width": 2000,
                                       "height": 2000, "aspect": "1:1"}, output_scale=1)
        (updates,) = cam.config.set_many_calls
        crop = updates["camera.crop_rect"]
        assert crop == {"v": 3, "x": 1000, "y": 500, "width": 2000, "height": 2000,
                        "aspect": "1:1"}
        w, h = updates["camera.width"], updates["camera.height"]
        assert abs(w / h - 1) < 0.02 and w <= 1000   # never upscaled (2000 sensor px = 1000 mode px)

    def test_crop_is_clipped_to_the_view(self):
        cam = _crop_cam()
        cam.set_camera_view(crop_rect={"x": 3000, "y": 0, "width": 2000, "height": 1000})
        crop = cam.config.set_many_calls[0]["camera.crop_rect"]
        assert crop["x"] + crop["width"] <= 4056

    def test_over_the_mode_fps_is_clamped(self):
        cam = _crop_cam()
        out = cam.set_camera_view(fps=60)
        assert out["result"] == "success" and out["clamped_from_fps"] == 60
        assert cam.config.set_many_calls[0]["camera.fps"] == 40

    def test_refused_while_recording(self):
        cam = _crop_cam(recording=True)
        assert cam.set_camera_view(fps=30)["result"] == "error"
        assert cam.config.set_many_calls == []

    def test_over_the_pi_caps_is_clamped(self):
        cam = _crop_cam({"camera._max_pixel_rate": 1920 * 1080 * 30, "camera._max_fps": 60})
        out = cam.set_camera_view(crop_rect=None, output_scale=1, fps=40)
        assert out["result"] == "success"
        updates = cam.config.set_many_calls[0]
        w, h, f = updates["camera.width"], updates["camera.height"], updates["camera.fps"]
        assert w * h * f <= 1920 * 1080 * 30 and f < 40

    def test_client_keeps_its_pinned_mode_and_fps(self):
        cam = _crop_cam({"camera.sync_mode": "client", "camera.fps": 25,
                         "camera.sensor_mode_index": 0})
        cam.set_camera_view(sensor_mode_index=0, fps=10, output_scale=0.5)
        assert cam.config.set_many_calls[0]["camera.fps"] == 25

    def test_old_crop_call_maps_onto_the_view(self):
        cam = _crop_cam({"camera.output_scale": 0.5})
        assert cam.set_camera_crop({"x": 0.25, "y": 0.25, "width": 0.5,
                                    "height": 0.5})["result"] == "success"
        crop = cam.config.set_many_calls[0]["camera.crop_rect"]
        assert crop["v"] == 3 and crop["x"] == 1014 and crop["width"] == 2028
        cam.set_camera_crop(None)
        assert cam.config.set_many_calls[1]["camera.crop_rect"] == {"v": 3, "full": True}

    def test_legacy_shape_is_accepted(self):
        cam = _crop_cam()
        cam.set_camera_crop({"x": 0, "y": 0, "width": 640, "height": 360,
                             "preview_width": 640, "preview_height": 360})
        updates = cam.config.set_many_calls[0]
        assert updates["camera.crop_rect"]["v"] == 3
        assert abs(updates["camera.width"] / updates["camera.height"] - 16 / 9) < 0.03

    def test_invalid_crop_is_rejected(self):
        cam = _crop_cam()
        assert cam.set_camera_crop({"x": 0.9, "y": 0, "width": 0.5, "height": 0.5})["result"] == "error"
        assert cam.set_camera_view(crop_rect={"x": 0, "y": 0, "width": 10, "height": 10})["result"] == "error"
        assert cam.config.set_many_calls == []


class TestResolveView:
    """Startup: pick a mode, migrate a pre-v3 crop, keep or re-derive the size."""

    def _cam(self, values):
        cam = _crop_cam(values)
        cam._write_config_quietly = MagicMock(
            side_effect=lambda u: cam.config.values.update(u))
        cam.fps = 30
        return cam

    def test_old_band_config_keeps_its_view_and_size(self):
        cam = self._cam({})       # 1920x1080, no crop: the centred 16:9 band
        cam._resolve_view()
        (updates,) = [c.args[0] for c in cam._write_config_quietly.call_args_list]
        crop = updates["camera.crop_rect"]
        assert (crop["x"], crop["y"], crop["width"], crop["height"]) == _BAND_16_9
        assert "camera.width" not in updates            # size kept
        assert (cam.width, cam.height) == (1920, 1080)
        # and the ScalerCrop is the same band as before
        assert cam._target_scaler_crop() == _BAND_16_9

    def test_fresh_config_is_the_full_view(self):
        cam = self._cam({"camera.width": None, "camera.height": None})
        cam._resolve_view()
        assert cam.config.values["camera.crop_rect"] == {"v": 3, "full": True}
        assert abs(cam.width / cam.height - 4 / 3) < 0.01
        assert cam._target_scaler_crop() == _FULL_FOV

    def test_v3_size_that_no_longer_fits_is_rederived(self):
        cam = self._cam({"camera.crop_rect": {"v": 3, "full": True},
                         "camera.output_scale": 0.5})   # 1920x1080 on a 4:3 view
        cam._resolve_view()
        assert (cam.width, cam.height) == (1024, 766)

    def test_missing_mode_is_picked_and_saved(self):
        modes = [
            {"crop_limits": (0, 0, 4056, 3040), "size": (2028, 1520), "fps": 40.0},
            {"crop_limits": (0, 0, 4056, 3040), "size": (4056, 3040), "fps": 10.0},
            {"crop_limits": (696, 528, 2664, 1980), "size": (1332, 990), "fps": 120.0},
        ]
        cam = self._cam({"camera.sensor_mode_index": None})
        cam.sensor_modes = modes
        assert cam._resolve_mode_index() == 0
        cam._write_config_quietly.assert_called_with({"camera.sensor_mode_index": 0})

    def test_preview_mode_saves_nothing(self):
        cam = self._cam({"camera.crop_rect": {"v": 3, "full": True}})
        cam._preview_mode_index = 0
        cam._resolve_view()
        cam._write_config_quietly.assert_not_called()
        assert cam.width <= 1920


class TestCropEditing:
    def test_shows_the_full_area_and_reports_the_fov(self):
        cam = _crop_cam()
        assert cam.set_crop_editing(True)["result"] == "success"
        try:
            cam.picam2.set_controls.assert_called_with({"ScalerCrop": _FULL_FOV})
            (status,) = _sent(cam, "crop_editing")
            assert status["enabled"] is True and status["fov"] == [4056, 3040]
            assert status["base"] == [1920, 1080]
        finally:
            cam._end_crop_editing(restore=False)

    def test_disabling_restores_the_configured_view(self):
        cam = _crop_cam()
        cam.set_crop_editing(True)
        cam.set_crop_editing(False)
        cam.picam2.set_controls.assert_called_with({"ScalerCrop": _BAND_16_9})
        assert cam._crop_editing is False and cam._crop_editing_timer is None

    def test_times_out_by_itself(self):
        cam = _crop_cam()
        cam.CROP_EDITING_TIMEOUT_S = 0.05
        cam.set_crop_editing(True)
        time.sleep(0.3)
        assert cam._crop_editing is False
        cam.picam2.set_controls.assert_called_with({"ScalerCrop": _BAND_16_9})

    def test_refused_while_recording_or_without_preview(self):
        for cam in (_crop_cam(recording=True), _crop_cam(streaming=False)):
            assert cam.set_crop_editing(True)["result"] == "error"
            cam.picam2.set_controls.assert_not_called()

    def test_saving_a_crop_ends_editing(self):
        cam = _crop_cam()
        cam.set_crop_editing(True)
        cam.set_camera_crop({"x": 0, "y": 0, "width": 0.5, "height": 0.5})
        assert cam._crop_editing is False

    def test_reports_the_view_in_sensor_pixels(self):
        cam = _crop_cam({"camera.crop_rect": {"v": 3, "full": True}, "camera.output_scale": 0.5})
        cam.set_crop_editing(True)
        try:
            (status,) = _sent(cam, "crop_editing")
            assert status["limits"] == list(_FULL_FOV)
            assert status["crop"] == {"v": 3, "full": True} and status["output_scale"] == 0.5
        finally:
            cam._end_crop_editing(restore=False)

    def test_previewing_another_mode_and_putting_it_back(self):
        cam = _crop_cam({"camera.sensor_mode_index": 0})
        cam._restart_camera_stream = MagicMock()
        cam.sensor_modes = [_MODE2, {**_MODE2, "size": (4056, 3040), "fps": 10.0}]
        cam.set_crop_editing(True, mode_index=1)
        assert cam._preview_mode_index == 1
        cam._restart_camera_stream.assert_called_once()
        cam.set_crop_editing(False)
        assert cam._preview_mode_index is None
        assert cam._restart_camera_stream.call_count == 2


# ---------------------------------------------------------------------------
class TestIrFilterRemoved:
    @pytest.mark.parametrize("model, expected", [
        ("imx708_noir", True),
        ("imx708_wide_noir", True),
        ("IMX708_NOIR", True),
        ("imx708", False),
        ("imx708_wide", False),
        ("imx477", None),          # HQ: same name with or without the filter
        ("", None),
    ])
    def test_judged_from_model_name(self, model, expected):
        assert _ir_filter_removed(model) is expected


# _write_recording_json — the per-segment provenance sidecar (A3 of
# plans/multicam-frame-alignment-and-sync-provenance.md)
# ---------------------------------------------------------------------------

class TestRecordingJson:
    def _cam(self, tmp_path):
        cfg = MagicMock()
        cfg.get.side_effect = lambda key, default=None: {
            "camera.sync_mode": "client",
        }.get(key, default)
        return _make_camera(
            config=cfg, fps=30, facade=MagicMock(),
            sensor_model="imx477", ir_filter_removed=None,
        ), tmp_path

    def test_writes_pre_remux_authoritative_counts(self, tmp_path):
        import json
        cam, _ = self._cam(tmp_path)
        vid = str(tmp_path / "sess_cam_(0_x).ts")
        cam._write_recording_json(vid, 1_000_000_000, 61_000_000_000, 1800, 4)

        out = tmp_path / "sess_cam_(0_x)_recording.json"
        data = json.loads(out.read_text())
        assert data["video_file"] == "sess_cam_(0_x).ts"
        assert data["csv_rows_written"] == 1800
        assert data["encoder_window_s"] == pytest.approx(60.0)
        assert data["sync_mode"] == "client"
        assert data["fps_target"] == 30
        assert data["sensor_model"] == "imx477"
        assert data["ir_filter_removed"] is None   # HQ: can't tell
        assert data["dropped_before_total"] == 4
        assert data["positioning_timestamps_remuxed"] is True
        # ffprobe absent in the test env -> encoded count unknown, not an error
        assert data["encoded_frames"] is None
        assert data["deficit_vs_csv"] is None
        cam.facade.stage_file_for_export.assert_called_once_with(str(out))

    def test_records_the_encoder_drop_deficit_when_ffprobe_available(self, tmp_path):
        import json
        cam, _ = self._cam(tmp_path)
        vid = str(tmp_path / "c_(0_x).ts")
        with patch.object(cam, "_probe_encoded_frames", return_value=1794):
            cam._write_recording_json(vid, 0, 60_000_000_000, 1800, 6)
        data = json.loads((tmp_path / "c_(0_x)_recording.json").read_text())
        assert data["encoded_frames"] == 1794
        assert data["deficit_vs_csv"] == 6      # 1800 rows - 1794 in container

    def test_never_raises_out_of_the_stop_path(self, tmp_path):
        cam, _ = self._cam(tmp_path)
        cam.facade.add_session_file.side_effect = RuntimeError("boom")
        # A failure here must not propagate into _stop_recording.
        cam._write_recording_json(
            str(tmp_path / "x.ts"), 1, 2, 0, 0
        )
        cam.logger.warning.assert_called()


# ---------------------------------------------------------------------------
# Segment rotation: no blocking probe on the rotation path (A8, 2026-10-01)
# ---------------------------------------------------------------------------

class TestRotationDoesNotBlockOnProbe:
    """The closed segment's full-file ffprobe ran before the split and took
    ~14 s on an SD card, losing up to 9.5 s of video per rotation."""

    def _cam(self, tmp_path):
        closing = tmp_path / "sess_cam_(0_x).ts"
        closing.write_bytes(b"x" * 100)
        cam = _make_camera(facade=MagicMock(), current_video_segment=str(closing),
                           _frame_id=1800, _segment_dropped=3,
                           _segment_encoder_start_ns=1, file_output=MagicMock(),
                           _finalise_thread=None)
        cam._close_timestamp_csv = MagicMock()
        cam._open_timestamp_csv = MagicMock()
        cam._get_video_filename = MagicMock(return_value=str(tmp_path / "next.ts"))
        cam._check_file_exists = MagicMock(return_value=True)
        return cam, str(closing)

    def test_split_happens_before_any_probe(self, tmp_path):
        cam, closing = self._cam(tmp_path)
        order = []
        cam.file_output.split_output.side_effect = lambda *_a: order.append("split")
        cam._write_recording_json = MagicMock(
            side_effect=lambda *_a: order.append("probe"))
        cam.facade.stage_file_for_export.side_effect = (
            lambda p: order.append(("stage", os.path.basename(p))))
        with patch("src.modules.camera_base.PyavOutput"):
            cam._start_new_video_segment()
        cam._finalise_thread.join(timeout=10)
        assert order[0] == "split"
        assert order.index("probe") < order.index(("stage", os.path.basename(closing)))

    def test_finalise_stages_even_if_the_probe_fails(self, tmp_path):
        cam, closing = self._cam(tmp_path)
        cam._write_recording_json = MagicMock(side_effect=RuntimeError("ffprobe died"))
        cam._finalise_closed_segment(closing, 1, 2, 10, 0, settle_s=0.01)
        cam.facade.stage_file_for_export.assert_called_once_with(closing)

    def test_stop_waits_for_an_in_flight_finalise(self, tmp_path):
        cam, _closing = self._cam(tmp_path)
        t = MagicMock()
        t.is_alive.return_value = True
        cam._finalise_thread = t
        cam._join_segment_finalise(timeout=5)
        t.join.assert_called_once_with(timeout=5)

    def test_probe_runs_at_idle_priority(self, tmp_path):
        cam, closing = self._cam(tmp_path)
        run = MagicMock(return_value=MagicMock(stdout="1800\n"))
        with patch("src.modules.camera_base.subprocess.run", run), \
             patch("src.modules.camera_base.shutil.which", return_value="/usr/bin/x"):
            assert cam._probe_encoded_frames(closing) == 1800
        argv = run.call_args[0][0]
        assert argv[:5] == ["ionice", "-c3", "nice", "-n", "19"]
        assert "ffprobe" in argv


# ---------------------------------------------------------------------------
# Test D (2026-10-04): never reconfigure the camera mid-recording, and never
# strand the final segment on a stop error.
# ---------------------------------------------------------------------------

def _recording_cam(recording=True):
    cam = _make_camera(
        picam2=MagicMock(), is_streaming=True, has_autofocus=False, fps=30,
        mode={"crop_limits": _FULL_FOV}, sensor_modes=[],
        _deferred_restart_keys=set(),
    )
    cam.picam2.camera_properties = {"ScalerCropMaximum": _FULL_FOV}
    cam._configure_module_extra = MagicMock()
    cam._cache_frame_config = MagicMock()
    cam._ae_tuning_controls = lambda: {}
    cam._compute_scaler_crop_rect = MagicMock(return_value=None)
    cam.config = MagicMock()
    cam.config.get.side_effect = lambda key, default=None: default
    cam.recording = MagicMock(is_recording=recording)
    cam.stop_streaming = MagicMock()
    cam.start_streaming = MagicMock()
    cam._configure_camera = MagicMock()
    return cam


class TestNoMidRecordingRestart:
    def test_restart_key_while_recording_is_deferred(self):
        cam = _recording_cam(recording=True)
        cam.configure_module_special(["camera.sync_mode", "camera.fps"])
        cam._configure_camera.assert_not_called()
        cam.stop_streaming.assert_not_called()
        assert cam._deferred_restart_keys == {"camera.sync_mode"}
        cam.picam2.set_controls.assert_called()      # live controls still applied

    def test_deferred_restart_runs_when_recording_stops(self):
        cam = _recording_cam(recording=True)
        cam.configure_module_special(["camera.sync_mode"])
        cam.recording.is_recording = False
        cam.on_recording_stopped()
        cam._configure_camera.assert_called_once()
        assert cam._deferred_restart_keys == set()

    def test_restart_key_when_idle_restarts_immediately(self):
        cam = _recording_cam(recording=False)
        with patch("src.modules.camera_base.time.sleep"):
            cam.configure_module_special(["camera.sync_mode"])
        cam._configure_camera.assert_called_once()


class TestStopMainEncoderFallback:
    def test_stale_encoder_handle_falls_back_to_stopping_all(self):
        cam = _make_camera(picam2=MagicMock(), main_encoder=object())
        cam.picam2.stop_encoder.side_effect = [RuntimeError("Encoder already stopped"), None]
        cam._stop_main_encoder()
        assert cam.picam2.stop_encoder.call_args_list[-1].args == ()


class TestStopRecordingNeverStrandsSegment:
    def test_error_after_encoder_stop_still_stages_segment(self):
        cam = _make_camera(
            picam2=MagicMock(), main_encoder=MagicMock(), facade=MagicMock(),
            current_video_segment="/rec/pending/s_cam_(71_x).ts",
            _encoder_active=True,
        )
        cam._join_segment_finalise = MagicMock(side_effect=RuntimeError("boom"))
        cam._close_timestamp_csv = MagicMock()
        assert cam._stop_recording() is True
        cam.facade.stage_file_for_export.assert_called_with("/rec/pending/s_cam_(71_x).ts")
        cam._close_timestamp_csv.assert_called_once()

    def test_encoder_stop_failure_still_reports_failure(self):
        cam = _make_camera(picam2=MagicMock(), main_encoder=MagicMock(), facade=MagicMock())
        cam.picam2.stop_encoder.side_effect = OSError("dead")
        assert cam._stop_recording() is False
        cam.facade.stage_file_for_export.assert_not_called()


class TestTimestampPosition:
    """camera.timestamp_position puts the overlay on the viewed top or
    bottom edge, including when a skipped 90/270 rotation means the
    "viewed" edge is a raw side edge (compensate_k)."""

    TS = "2026-10-09 12:34:56.789"

    def _cam(self, position):
        cfg = {"camera.text_size": "medium"}
        if position is not None:
            cfg["camera.timestamp_position"] = position
        config = MagicMock()
        config.get.side_effect = lambda k, d=None: cfg.get(k, d)
        return _make_camera(config=config)

    def _ink(self, arr):
        rows = np.where(arr.any(axis=(1, 2)))[0]
        cols = np.where(arr.any(axis=(0, 2)))[0]
        assert rows.size and cols.size, "nothing drawn"
        return rows.min(), rows.max(), cols.min(), cols.max()

    @pytest.mark.parametrize("position,expect_top", [
        (None, True), ("top", True), ("bottom", False),
    ])
    def test_unrotated_frame(self, position, expect_top):
        arr = np.zeros((480, 640, 3), dtype=np.uint8)
        self._cam(position)._apply_timestamp(arr, self.TS)
        r0, r1, _c0, _c1 = self._ink(arr)
        if expect_top:
            assert r1 < 240
        else:
            assert r0 > 240
            assert r1 < 480            # nothing clipped off the bottom

    @pytest.mark.parametrize("k,position,expect_right", [
        (1, "top", True), (1, "bottom", False),
        (3, "top", False), (3, "bottom", True),
    ])
    def test_compensated_rotation(self, k, position, expect_right):
        arr = np.zeros((480, 640, 3), dtype=np.uint8)
        self._cam(position)._apply_timestamp(arr, self.TS, compensate_k=k)
        _r0, _r1, c0, c1 = self._ink(arr)
        if expect_right:
            assert c0 > 320
        else:
            assert c1 < 320

    def test_layout_cache_follows_a_position_change(self):
        cam = self._cam("top")
        a = np.zeros((480, 640, 3), dtype=np.uint8)
        cam._apply_timestamp(a, self.TS)
        cam.config.get.side_effect = lambda k, d=None: {
            "camera.text_size": "medium",
            "camera.timestamp_position": "bottom"}.get(k, d)
        b = np.zeros((480, 640, 3), dtype=np.uint8)
        cam._apply_timestamp(b, self.TS)
        assert self._ink(b)[0] > 240


# ---------------------------------------------------------------------------
# Wedged-camera guard: never picam2.stop() a camera that stopped delivering
# frames (libcamera freezes the interpreter); restart the service instead.
# ---------------------------------------------------------------------------

class TestWedgedCameraGuard:
    def _cam(self, started_ago, frame_ago, fps=30, recording=False):
        now = 1000.0
        picam2 = MagicMock(started=True)
        cam = _make_camera(
            picam2=picam2, fps=fps,
            _camera_started_mono=None if started_ago is None else now - started_ago,
            _last_frame_mono=None if frame_ago is None else now - frame_ago,
            recording=MagicMock(is_recording=recording),
            monitor_stream=MagicMock(),
            config=MagicMock(get=lambda k, d=None: d),
        )
        # Stop _configure_camera right after the stop/guard step.
        cam.monitor_stream.clear_frame.side_effect = RuntimeError("past stop")
        cam._restart_service_for_wedged_camera = MagicMock()
        return cam, now

    @pytest.mark.parametrize("started_ago, frame_ago, wedged", [
        (None, None, False),   # never started
        (1.0, None, False),    # just started, first frame not due yet
        (10.0, None, True),    # started long ago, no frame ever
        (10.0, 0.1, False),    # frames flowing
        (10.0, 5.0, True),     # frames stopped
        (10.0, 20.0, True),    # last frame is from before this start
    ])
    def test_camera_wedged(self, started_ago, frame_ago, wedged):
        cam, now = self._cam(started_ago, frame_ago)
        with patch("src.modules.camera_base.time.monotonic", return_value=now):
            assert cam._camera_wedged() is wedged

    def test_slow_fps_gets_a_longer_window(self):
        cam, now = self._cam(started_ago=10.0, frame_ago=5.0, fps=1)
        with patch("src.modules.camera_base.time.monotonic", return_value=now):
            assert cam._camera_wedged() is False  # 10 s window at 1 fps

    def test_wedged_camera_restarts_service_instead_of_stop(self):
        cam, now = self._cam(started_ago=10.0, frame_ago=None)
        with patch("src.modules.camera_base.time.monotonic", return_value=now):
            cam._configure_camera()
        cam.picam2.stop.assert_not_called()
        cam._restart_service_for_wedged_camera.assert_called_once()

    def test_healthy_camera_is_stopped(self):
        cam, now = self._cam(started_ago=10.0, frame_ago=0.1)
        with patch("src.modules.camera_base.time.monotonic", return_value=now):
            cam._configure_camera()
        cam.picam2.stop.assert_called_once()
        cam._restart_service_for_wedged_camera.assert_not_called()

    def test_recording_camera_is_never_exited(self):
        cam, now = self._cam(started_ago=10.0, frame_ago=None, recording=True)
        with patch("src.modules.camera_base.time.monotonic", return_value=now):
            cam._configure_camera()
        cam.picam2.stop.assert_called_once()
        cam._restart_service_for_wedged_camera.assert_not_called()

    @pytest.mark.parametrize("frame_ago, recording, started, exits", [
        (None, False, True, True),    # wedged, idle: restart without waiting for a config
        (0.1, False, True, False),    # frames flowing
        (None, True, True, False),    # never mid-recording
        (None, False, False, False),  # camera stopped (e.g. mid-reconfigure)
    ])
    def test_watchdog_poll_restarts_wedged_camera(
            self, frame_ago, recording, started, exits):
        cam, now = self._cam(started_ago=10.0, frame_ago=frame_ago, recording=recording)
        cam.picam2.started = started
        with patch("src.modules.camera_base.time.monotonic", return_value=now):
            assert cam._watchdog_alive()[0] is True
        assert cam._restart_service_for_wedged_camera.called is exits

    def test_start_picam_stamps_start_time(self):
        cam = _make_camera(picam2=MagicMock())
        with patch("src.modules.camera_base.time.monotonic", return_value=42.0):
            cam._start_picam()
        cam.picam2.start.assert_called_once()
        assert cam._camera_started_mono == 42.0



class TestSyncRoleSwitch:
    """libcamera keeps the sync socket of the first role it ran: a switched
    server sends nothing, so a server<->client change restarts the process."""

    def _cam(self, used, role, recording=False):
        cam = _make_camera(
            picam2=MagicMock(started=True),
            recording=MagicMock(is_recording=recording),
            monitor_stream=MagicMock(),
            config=MagicMock(get=lambda k, d=None: role if k == "camera.sync_mode" else d),
            _sync_roles_used=set(used),
        )
        cam.monitor_stream.clear_frame.side_effect = RuntimeError("past stop")
        cam._restart_service_for_sync_role = MagicMock()
        cam._camera_wedged = MagicMock(return_value=False)
        return cam

    @pytest.mark.parametrize("used, role, restarts", [
        ((), "server", False),             # first role of this process
        (("client",), "client", False),    # same role again
        (("client",), "server", True),     # client -> server: broken in place
        (("server",), "client", True),
        (("server",), "none", False),      # sync off needs no socket
    ])
    def test_role_change(self, used, role, restarts):
        cam = self._cam(used, role)
        cam._configure_camera()
        assert cam._restart_service_for_sync_role.called is restarts
        assert cam.picam2.stop.called is (not restarts)

    def test_first_role_survives_init(self):
        """__init__ runs the first _configure_camera; nothing after it in
        __init__ may reset the roles it recorded."""
        import inspect

        from src.modules import camera_base
        src = inspect.getsource(camera_base.CameraBase.__init__)
        assert "_sync_roles_used" not in src
        cam = self._cam((), "client")
        cam._sync_roles_used = cam._sync_roles_used | {"client"}
        assert camera_base.CameraBase._sync_roles_used == frozenset()

    def test_never_mid_recording(self):
        cam = self._cam(("client",), "server", recording=True)
        cam._configure_camera()
        cam._restart_service_for_sync_role.assert_not_called()


class TestSplitOrientation:
    """180° is done in the ISP as hflip+vflip (free) instead of np.rot90 on
    the capture thread; 90°/270° need a transpose and stay in software."""

    @pytest.mark.parametrize("hflip,vflip,rotation,expected", [
        (False, False, 0,   (False, False, 0)),
        (False, False, 180, (True,  True,  0)),
        (True,  False, 180, (False, True,  0)),
        (True,  True,  180, (False, False, 0)),
        (False, True,  90,  (False, True,  90)),
        (False, False, 270, (False, False, 270)),
    ])
    def test_split(self, hflip, vflip, rotation, expected):
        assert CameraBase._split_orientation(hflip, vflip, rotation) == expected


class TestPreviewIdleThrottle:
    """No preview viewer: the JPEG preview is encoded about once a second
    (snapshots stay fresh) instead of every frame."""

    def _cam(self, clients, idle_fps=1.0):
        # The real server class: client_count is a property (calling it, as a
        # MagicMock allowed, broke every preview on the rig, 2026-12-11).
        import threading

        from src.modules.mjpeg_stream import MJPEGStreamServer
        stream = MJPEGStreamServer.__new__(MJPEGStreamServer)
        stream._clients_lock = threading.Lock()
        stream._clients = {i: threading.Event() for i in range(clients)}
        cam = _make_camera(is_streaming=True, monitor_stream=stream,
                           _stream_interval_s=0.0, _last_stream_encode_time=0.0,
                           _PREVIEW_IDLE_FPS=idle_fps)
        cam.config = MagicMock()
        cam.config.get.side_effect = lambda key, default=None: default
        return cam

    @staticmethod
    def _frames(cam, n, dt=1 / 30):
        """Feed n frames dt apart; count those that reached make_array."""
        req = MagicMock()
        req.make_array.side_effect = RuntimeError("stop here")
        t = [1000.0]
        with patch("time.monotonic", side_effect=lambda: t[0]):
            for _ in range(n):
                cam._stream_post_callback(req)
                t[0] += dt
        return req.make_array.call_count

    def test_no_viewer_encodes_about_once_a_second(self):
        assert self._frames(self._cam(clients=0), 90) == 3   # 3 s at 30 fps

    def test_viewer_gets_every_frame(self):
        assert self._frames(self._cam(clients=1), 90) == 90

    def test_subclass_can_opt_out(self):
        assert self._frames(self._cam(clients=0, idle_fps=None), 90) == 90

    def test_hailo_opts_out(self):
        from src.modules.variants.hailo_camera.hailo_camera_module import (
            HailoCameraModule,
        )
        assert HailoCameraModule._PREVIEW_IDLE_FPS is None


class TestCallbackCost:
    def test_reports_per_frame_ms_and_resets(self):
        cam = _make_camera(_cb_pre_s=0.3, _cb_post_s=0.03, _cb_window_s=10.0,
                           _cb_thread_cpu0=None)
        with patch("time.thread_time", return_value=5.0):
            assert cam._callback_cost_text(100) == ", callbacks pre 3.0 / post 0.3 ms a frame"
        assert cam._cb_pre_s == 0.0 and cam._cb_post_s == 0.0
        cam._cb_pre_s = 0.1
        with patch("time.thread_time", return_value=11.0):
            text = cam._callback_cost_text(100)
        assert text.endswith("camera thread 60% of a core")

    def test_timed_callbacks_accumulate(self):
        cam = _make_camera(_cb_pre_s=0.0, _cb_post_s=0.0)
        cam._frame_precallback = MagicMock()
        cam._stream_post_callback = MagicMock(side_effect=RuntimeError)
        cam._timed_precallback("req")
        with pytest.raises(RuntimeError):
            cam._timed_post_callback("req")
        cam._frame_precallback.assert_called_once_with("req")
        assert cam._cb_pre_s > 0 and cam._cb_post_s > 0


class TestMonochromeInIsp:
    """Monochrome = ISP Saturation 0 where the camera has the control; the
    per-frame software conversion only as a fallback."""

    def _cam(self, mono, controls=("Saturation",)):
        cam = _make_camera(picam2=MagicMock(camera_controls={c: (0, 32, 1) for c in controls}))
        cam.config = MagicMock()
        cam.config.get.side_effect = lambda k, d=None: {"camera.monochrome": mono}.get(k, d)
        return cam

    def test_saturation_zero_when_monochrome(self):
        assert self._cam(True)._saturation_controls() == {"Saturation": 0.0}
        assert self._cam(False)._saturation_controls() == {"Saturation": 1.0}

    def test_no_software_conversion_when_isp_does_it(self):
        cam = self._cam(True)
        cam._cache_frame_config()
        assert cam._cb_monochrome is False

    def test_software_fallback_without_the_control(self):
        cam = self._cam(True, controls=())
        assert cam._saturation_controls() == {}
        cam._cache_frame_config()
        assert cam._cb_monochrome is True


class TestPreviewMaxFps:
    def test_default_every_frame_up_to_35_fps(self):
        assert _make_camera(fps=30)._preview_interval_s() == 0.0
        assert _make_camera(fps=60)._preview_interval_s() == pytest.approx(1 / 24)

    def test_type_cap(self):
        cam = _make_camera(fps=30, _PREVIEW_MAX_FPS=15.0)
        assert cam._preview_interval_s() == pytest.approx(1 / 15)

    def test_dual_camera_caps_its_preview(self):
        from src.modules.variants.dual_camera.dual_camera_module import DualCameraModule
        assert DualCameraModule._PREVIEW_MAX_FPS == 15.0


class TestTimestampCsvSurvivesAKill:
    """A killed camera process (systemctl kill, watchdog, crash) left its
    video with an empty timestamps CSV: rows sat in the file's 1 MiB write
    buffer until close. The flush worker now pushes them to the OS every
    _CSV_OS_FLUSH_S, so a reader sees them with the file still open."""

    def _cam(self, path):
        import collections
        import csv
        import threading

        cam = _make_camera(_csv_row_buffer=collections.deque(),
                           _csv_flush_stop=threading.Event())
        cam._CSV_OS_FLUSH_S = 0.1
        cam._CSV_FSYNC_S = 0.2
        cam._timestamp_csv_file = open(path, "w", newline="", buffering=1 << 20)
        cam._timestamp_csv_writer = csv.writer(cam._timestamp_csv_file)
        return cam

    def test_rows_reach_the_file_while_it_is_open(self, tmp_path):
        import threading

        path = tmp_path / "ts.csv"
        cam = self._cam(path)
        t = threading.Thread(target=cam._csv_flush_worker, daemon=True)
        t.start()
        try:
            for i in range(30):
                cam._csv_row_buffer.append([i, 1_000 + i])
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                if path.read_text().count("\n") == 30:
                    break
                time.sleep(0.05)
            assert path.read_text().count("\n") == 30   # file still open
        finally:
            cam._csv_flush_stop.set()
            t.join(2)
            cam._timestamp_csv_file.close()

    def test_flush_after_close_only_warns(self, tmp_path):
        cam = self._cam(tmp_path / "ts.csv")
        cam._timestamp_csv_file.close()
        cam._flush_csv_file(sync=True)             # no exception
        cam.logger.warning.assert_called_once()
