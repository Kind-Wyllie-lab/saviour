#!/usr/bin/env python3
"""
SAVIOUR System - Camera Base Class

Shared infrastructure for every Picamera2-backed module (plain camera, loom
camera, APA camera, and any future camera variant). Ported from the original
camera_module.py, which had no module-specific logic of its own and so was
the natural reference implementation for what's actually shared.

Concrete camera modules subclass CameraBase and override a small set of
named hooks to add their own per-frame processing (tracking, detection,
overlays) and CSV columns — everything else (Picamera2 lifecycle, MJPEG
streaming server, segmented recording, the timestamp CSV sidecar, and base
overlay drawing) lives here once.

Author: Andrew SG
"""

import collections
import csv
import datetime
import json
import logging
import math
import os
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from typing import Any

import cv2
import numpy as np
from flask import request

sys.path.append(os.path.dirname(os.path.dirname(os.path.dirname(__file__))))
from src.shared.libcamera_log import apply_log_levels  # noqa: E402

apply_log_levels()  # must run before libcamera loads (picamera2 import)

from picamera2 import MappedArray, Picamera2  # noqa: E402 -- after apply_log_levels
from picamera2.encoders import H264Encoder  # noqa: E402
from picamera2.outputs import PyavOutput, SplittableOutput  # noqa: E402

from modules.camera_limits import capped_fps
from modules.mjpeg_stream import MJPEGStreamServer
from modules.module import Module, check, command
from src.modules import crop_geometry, exposure_check
from src.modules.overlay_text import draw_boxed_text
from src.shared import frame_clock
from src.shared.ratelimit_log import RateLimitedLogger


def _ir_filter_removed(sensor_model: str) -> bool | None:
    """Whether the sensor has no IR-cut filter, judged from libcamera's model
    name alone. Official NoIR Camera Module 3s identify themselves (the
    driver reads the variant off the module: imx708_noir, imx708_wide_noir),
    so any imx708 is known either way. Other sensors (HQ imx477 etc.) report
    the same name with or without the filter, so the answer is None."""
    model = (sensor_model or "").lower()
    if "noir" in model:
        return True
    if model.startswith("imx708"):
        return False
    return None


@dataclass
class FrameTiming:
    """Per-frame timing/CSV values computed once and shared with subclass hooks."""
    timestamp_ns: int
    timestamp_utc: str
    ts_label: str          # "{module_name} {utc string}" — the on-frame overlay string
    actual_fps: float | None
    delta_ms: Any           # float or "" — same convention as the base CSV columns
    dropped_before: Any      # int or ""
    exposure_time_us: Any    # int or "" — from Picamera2 metadata, exposed so a
    analogue_gain: Any        # float or "" — subclass hook can detect AE hunting


def _pixel_array(picam2) -> list:
    """The sensor's full pixel array [w, h], or [] when unknown."""
    try:
        return list(picam2.camera_properties.get("PixelArraySize") or [])
    except Exception:  # noqa: BLE001 -- no camera / mock
        return []


class _FrameShim:
    """Adapts a plain ndarray to the MappedArray.array interface used by
    _process_lores_frame hooks, without any DMA buffer involvement."""
    __slots__ = ("array",)
    def __init__(self, arr: np.ndarray) -> None:
        self.array = arr


class CameraBase(Module):
    """Shared Picamera2 module base. Directly instantiable — a camera variant
    with no unique logic (e.g. plain CameraModule) needs only to set
    CONFIG_FILENAME."""

    CONFIG_FILENAME: str = "camera_config.json"
    CSV_EXTRA_COLUMNS: list = []          # subclass override, e.g. ["cx", "cy", "zone_state", "event"]
    _BUFFER_COUNT = 16
    _DEFAULT_BITRATE_MB = 5
    # Crop-editing full view reverts after this unless the editor refreshes it.
    CROP_EDITING_TIMEOUT_S = 90
    _STREAM_FPS = 24  # cap for high-fps cameras; low-fps cameras pass every frame
    # With nobody watching the preview, JPEG-encode it this often (so
    # /snapshot.jpg is never more than a second old) instead of every frame:
    # two 2304x1296@30 cameras on one Pi dropped frames from the CPU it took.
    # None = every frame regardless (a subclass whose per-frame work hangs off
    # the preview callback, e.g. hailo detection).
    _PREVIEW_IDLE_FPS: float | None = 1.0
    # Highest rate a watched preview is encoded at, whatever the camera's
    # (None = every frame up to 35 fps, _STREAM_FPS above). A type that runs
    # near its CPU limit lowers it so watching never costs recorded frames.
    _PREVIEW_MAX_FPS: float | None = None

    BASE_CSV_COLUMNS = [
        "frame_id", "timestamp_ns", "timestamp_utc", "wall_mono_offset_s",
        "delta_ms", "dropped_before", "sync_lag_us", "exposure_time_us",
        "analogue_gain", "colour_gain_r", "colour_gain_b",
    ]

    # libcamera FrameSync roles (server/client) this process has run. Set by
    # _configure_camera, whose first call is inside __init__: never assign it
    # in __init__ (that wiped the first role, 2026-12-11). Rebinding with |
    # keeps this shared default empty.
    _sync_roles_used: frozenset = frozenset()
    # A sensor mode shown while the view editor is open, not saved
    # (set_crop_editing mode_index); None = the configured mode.
    _preview_mode_index: int | None = None
    # Index of the mode the camera runs now (configured or previewed).
    _active_mode_index: int | None = None

    # Config keys that require a full camera stop/reconfigure/restart.
    _CAMERA_RESTART_KEYS = {
        "camera.sensor_mode_index", "camera.width", "camera.height",
        "camera.bitrate_mb", "camera.sync_mode", "camera.sync_lock_exposure",
        "camera.sync_lock_awb", "camera.hflip", "camera.vflip", "camera.rotation",
    }
    # Config keys that can be applied live via set_controls() without stopping.
    _CAMERA_CONTROLS_ONLY_KEYS = {
        "camera.gain", "camera.brightness", "camera.contrast", "camera.exposure_time",
        "camera.manual_exposure", "camera.ae_enable",
        "camera.lens_position", "camera.autofocus_mode",
        "camera.crop_rect", "camera.sharpness", "camera.noise_reduction_mode",
        "camera.exposure_value", "camera.ae_metering_mode",
        "camera.ae_constraint_mode", "camera.ae_exposure_mode",
    }
    # libcamera's NoiseReductionMode enum (control_ids_draft.yaml) -- only the
    # three modes relevant to a continuous video pipeline are offered;
    # Minimal/ZSL are omitted (ZSL is a stills zero-shutter-lag mode, not
    # applicable here). "fast" matches Picamera2's own implicit default for a
    # video configuration, so a device with no explicit override behaves
    # identically to before this config key existed.
    _NR_MODE_MAP = {"off": 0, "fast": 1, "high_quality": 2}
    # libcamera AGC tuning enums (control_ids.yaml). These bias how auto
    # gain/exposure behaves and only take effect while AeEnable is true; they
    # are harmless no-ops otherwise, so they are always included in the control
    # set alongside Contrast/Sharpness. The default value of each maps to
    # libcamera's own default (index 0 for metering/constraint, "normal" for
    # exposure mode), so a device with no explicit override behaves exactly as
    # before these keys existed.
    _AE_METERING_MAP = {"centre_weighted": 0, "spot": 1, "matrix": 2}
    _AE_CONSTRAINT_MAP = {"normal": 0, "highlight": 1, "shadows": 2}
    _AE_EXPOSURE_MAP = {"normal": 0, "short": 1, "long": 2}

    def __init__(self, module_type: str):
        super().__init__(module_type)
        self.config.load_module_config(self.CONFIG_FILENAME)

        # Camera attributes -- set to their "no hardware" values before the
        # probe below so every attribute exists even if it fails.
        self.height = None
        self.width = None
        self.fps = None
        self.mode = None
        self.gain = None
        self.picam2 = None
        self.sensor_modes = []
        self.sensor_model = ""
        self.has_autofocus = False
        # True/False when the sensor model tells us (see _ir_filter_removed),
        # None when it can't (e.g. an HQ imx477 with the filter cut off by
        # hand looks identical to a stock one).
        self.ir_filter_removed: bool | None = None
        # None once a sensor is confirmed present and configured; otherwise a
        # human-readable reason. Surfaced two ways: passively every heartbeat
        # via get_health(), and as the explicit failure reason from the
        # _check_picam() readiness check (validate_readiness(), the New
        # Session drawer's readiness summary). A missing/dead camera must
        # never crash module startup (Picamera2() raises when no sensor is
        # detected; a crash looks like a powered-off device). The module
        # always starts and registers; recording/streaming are unavailable
        # until a sensor is connected and the module restarted.
        self.hardware_fault: str | None = None

        try:
            # The connector this process drives: 0 except camera 1 of a
            # dual_camera Pi (Module.instance_index).
            self.picam2 = Picamera2(self.camera_index)
            self.sensor_modes = self.picam2.sensor_modes
            self.sensor_model = self.picam2.camera_properties.get("Model", "").lower()
            self.has_autofocus = "imx708" in self.sensor_model
            self.ir_filter_removed = _ir_filter_removed(self.sensor_model)
            self.logger.info(
                f"Sensor model: {self.sensor_model!r}, "
                f"autofocus: {self.has_autofocus}, "
                f"IR filter removed: {self.ir_filter_removed}"
            )
            time.sleep(0.1)
        except Exception as e:
            self.picam2 = None
            self.hardware_fault = f"No camera sensor detected: {e}"
            self.logger.error(
                f"{self.hardware_fault} -- module will still start and register "
                "with the controller, but recording/streaming are unavailable "
                "until a sensor is connected and the module is restarted."
            )

        # Streaming variables
        self.monitor_stream = MJPEGStreamServer(logger=self.logger, name="Camera")
        self.register_routes()

        self.last_frame_timestamp = None
        self._last_stream_encode_time = 0.0
        self._stream_interval_s = 0.0
        # Wall-clock time _frame_precallback last ran at all -- distinct from
        # last_frame_timestamp (the frame's own hardware timestamp, used for
        # delta_ms/fps math). Used by _check_recording_alive() to detect the
        # capture pipeline going silent; updated unconditionally regardless
        # of streaming/recording state, since _frame_precallback itself is
        # never overridden by subclasses (unlike the smaller per-frame
        # hooks), so this is a reliable proxy for "is libcamera still
        # delivering frames at all" for every camera variant.
        self._last_frame_wall_time = None
        # Monotonic twins for _camera_wedged(): PTP can step the wall clock
        # at startup, which would fake a long silence.
        self._last_frame_mono = None
        self._camera_started_mono = None

        # Rolling capture-cadence window: (monotonic_s, delta_ms, dropped_before)
        # appended every frame with a numeric inter-frame delta by
        # _frame_precallback (streaming OR recording), pruned to the last
        # recording._cadence_window_secs. _capture_cadence_status() turns it
        # into a rate-CV / estimated-drop-fraction / measured-fps reading,
        # consumed by the _check_capture_cadence health check (advisory) and
        # by _check_recording_alive (so sustained drops raise the same
        # recording-health warning as total silence). One append + a short
        # popleft loop per frame.
        self._cadence_window = collections.deque()
        # Sum of dropped_before over _cadence_window, kept in step with it so
        # the preview's dropped-frames badge needn't re-sum every frame.
        self._cadence_dropped = 0
        # Raw frame timestamps (ns) for the live FrameSync check: the newest
        # ~10 s are fitted to a frame clock (src/shared/frame_clock.py) for
        # each heartbeat, so the controller can compare a sync client's frame
        # phase with its server's while recording. maxlen covers 10 s at
        # 200 fps.
        self._frame_clock_ts = collections.deque(maxlen=2048)

        # Configure camera -- skipped entirely if no sensor was found above.
        # A configure-time failure (sensor present but unhappy, e.g. a bad
        # ribbon cable) is folded into the same hardware_fault/picam2=None
        # state as "no sensor at all" -- both mean recording/streaming are
        # unavailable, and distinguishing them further isn't worth the
        # complexity here.
        if self.picam2 is not None:
            time.sleep(0.1)
            try:
                self._configure_camera()
            except Exception as e:
                self.hardware_fault = f"Camera found but failed to configure: {e}"
                self.logger.error(self.hardware_fault)
                self.picam2 = None
            time.sleep(0.1)

        # State flags
        self.is_recording = False
        # Restart-class config keys received while recording, applied once it
        # stops (see configure_module_special / on_recording_stopped).
        self._deferred_restart_keys: set = set()
        self._crop_editing = False
        self._crop_editing_timer: threading.Timer | None = None
        self.is_streaming = False

        # Per-frame callback caches — updated by _cache_frame_config()
        self._cb_monochrome        = False
        self._cb_overlay_timestamp = True
        self._cb_flip_code         = None   # None | -1 | 0 | 1 — hflip/vflip are done via hardware Transform
        self._cb_module_name       = None
        self._cache_frame_config()

        # Off-thread CSV write buffer: pre_callback appends rows here;
        # a background thread drains them so file I/O never stalls capture.
        self._csv_row_buffer  = collections.deque()
        self._csv_flush_stop  = threading.Event()
        self._csv_flush_thread = None  # type: Optional[threading.Thread]

        # Segment based recording
        self.current_video_segment = None
        # Background finalisation of the segment closed at the last rotation
        # (probe + _recording.json + stage); see _finalise_closed_segment.
        self._finalise_thread: threading.Thread | None = None
        self.last_video_segment = None

        # Pre-created segment for scheduled starts (set by _pre_create_first_segment,
        # consumed by _start_new_recording so start_encoder() is the only call at t0)
        self._prestaged_segment = None

        # Per-frame timestamp CSV sidecar
        self._timestamp_csv_file = None
        self._timestamp_csv_writer = None
        self._current_csv_path = None
        self._frame_id = 0
        self._csv_prev_ns = None  # previous frame timestamp for delta/drop calculation
        self._segment_dropped = 0  # frames estimated dropped in the current segment

        # True only between start_encoder() and stop_encoder(). The CSV row for a
        # frame is written only while this holds, so the sidecar covers exactly
        # the encoder's active window rather than the (wider) open/close-CSV
        # window — otherwise _frame_precallback logs rows for frames captured
        # before the encoder started / after it stopped, and the CSV ends up
        # with more rows than the video has frames (row i then no longer lines
        # up with video frame i for downstream alignment).
        self._encoder_active = False
        self._encoder_start_ns = 0
        self._encoder_stop_ns = 0
        # Start of the *current* segment's encoder window (advanced on each
        # segment rotation), for the per-segment _recording.json.
        self._segment_encoder_start_ns = 0

        # Periodic "still capturing" throughput line while recording — makes a
        # silently-wedged pipeline visible after the fact in the journal
        # (recording.camera_throughput_log_secs, 0 disables).
        self._throughput_last_log_s = 0.0
        self._throughput_last_frame_id = 0

        # Coalesces per-frame failure spam (a camera throwing on every frame,
        # missing timestamp metadata) into one line + periodic count + a
        # recovery notice — see RateLimitedLogger.
        self._rl_log = RateLimitedLogger(self.logger, interval_s=30.0)

        self._preview_timing: FrameTiming | None = None

        # --- Exposure clipping indicator (data-quality warning, coarse) ---
        # A blown-out (or crushed-black) frame has no detail and also breaks
        # motion/AE logic downstream -- and it's easy to miss on a small
        # preview. Sampled from the capture thread on a throttled interval
        # (runs whenever the camera is capturing, not just while streaming);
        # overlaid on the preview and reported in the health snapshot.
        # Advisory only, never gates.
        self._exposure_sample_history: collections.deque = collections.deque(maxlen=3)
        self._exposure_over_pct = 0.0    # % of sampled pixels at/near white
        self._exposure_under_pct = 0.0   # % at/near black
        # exposure_check verdict over the history: "ok" | "over" | "under" |
        # "low_contrast"; and the latest sample (histogram etc.) for the
        # camera card's /exposure.json.
        self._exposure_verdict = "ok"
        self._exposure_latest: dict | None = None
        self._exposure_last_sample_s = 0.0
        # so the WARNING log fires on the transition, not every frame
        self._exposure_warned = False


    """Self Check"""
    @check()
    def _check_picam(self) -> tuple:
        if not self.picam2:
            return False, self.hardware_fault or "No camera hardware detected"
        return True, f"{self.sensor_model or 'camera'} present"

    @check()
    def _check_capture_cadence(self) -> tuple:
        """Advisory: capture-rate stability + estimated drop rate over the
        last ~recording._cadence_window_secs (streaming or recording). Never
        blocks readiness -- a bad reading predicts that this camera will
        drop frames in a recording, usually from CPU/NPU contention
        (hailo inference, high preview fps, a loaded Pi). It bites the
        libcamera sync *client* worst. Cross-check with framesync_report.json
        / tools/analyse_framesync.py before trusting a multi-camera session."""
        if not self.picam2:
            return True, "no camera"
        level, detail, _ = self._capture_cadence_status()
        if level == "insufficient":
            return True, "capture cadence: warming up"
        if level == "warn":
            return True, detail
        return True, f"capture cadence ok ({detail})"


    @command()
    def get_sensor_modes(self):
        if not self.sensor_modes:
            return {"sensor_modes": []}

        # Identify the largest crop area across all modes to distinguish full-FoV modes.
        max_area = max(
            m['crop_limits'][2] * m['crop_limits'][3]
            for m in self.sensor_modes
        )

        enriched = []
        for i, mode in enumerate(self.sensor_modes):
            crop = mode['crop_limits']
            mode_area = crop[2] * crop[3]
            if mode_area >= max_area:
                fov = "Full FoV"
            else:
                pct = round(100 * mode_area / max_area)
                fov = f"Partial FoV ({pct}%)"

            w, h = mode['size']
            fps = mode['fps']
            binning = max(1, round(crop[2] / w)) if w else 1
            enriched.append({
                "fov_pct": round(100 * mode_area / max_area),
                "binning": binning,
                "index": i,
                "size": [w, h],
                "fps": round(fps, 1),
                "bit_depth": mode['bit_depth'],
                "crop_limits": list(crop),
                "format": str(mode['format']),
                "label": f"Mode {i}: {w}×{h} @ {fps:.0f}fps — {fov}",
            })

        return {
            "sensor_modes": enriched,
            "pixel_array": _pixel_array(getattr(self, "picam2", None)),
            "sensor_model": self.sensor_model,
            "has_autofocus": self.has_autofocus,
            "ir_filter_removed": self.ir_filter_removed,
        }


    @command()
    def set_camera_crop(self, crop_rect: dict | None) -> dict:
        """Older crop call, kept for scripts: ``{"x", "y", "width",
        "height"}`` as fractions 0..1 of the current mode's field of view
        (or the pre-2026-10 pixel shape with preview_width/height), or None
        for the full view. Saved through set_camera_view, keeping the mode,
        scale and fps."""
        if crop_rect is None:
            return self.set_camera_view(crop_rect=None)
        mode = self._crop_mode()
        if not mode:
            return self._crop_error("Sensor modes not available yet")
        limits = tuple(int(v) for v in mode["crop_limits"])
        try:
            norm = (crop_geometry.legacy_to_normalised(crop_rect, limits)
                    if "preview_width" in crop_rect else crop_rect)
            norm = crop_geometry.validate_normalised(norm)
        except (ValueError, TypeError, KeyError) as e:
            return self._crop_error(f"Invalid crop: {e}")
        x, y, w, h = crop_geometry.normalised_to_sensor(norm, limits)
        return self.set_camera_view(
            crop_rect={"x": x, "y": y, "width": w, "height": h},
            aspect=crop_rect.get("aspect", "free"))


    def _crop_error(self, message: str) -> dict:
        self.logger.warning(f"Crop: {message}")
        self.communication.send_status({"type": "camera_crop_updated", "error": message})
        return {"result": "error", "error": message}


    def _crop_mode(self) -> dict | None:
        """The sensor mode a crop is relative to: the active one, else the
        configured one."""
        mode = getattr(self, "mode", None)
        if not mode and self.sensor_modes:
            idx = int(self.config.get("camera.sensor_mode_index", 0) or 0)
            mode = self.sensor_modes[max(0, min(idx, len(self.sensor_modes) - 1))]
        return mode or None


    def _target_scaler_crop(self) -> tuple[int, int, int, int] | None:
        """The ScalerCrop to apply for the current config: the v3 crop
        clipped to the mode's field of view (the whole view when none),
        trimmed to the output's aspect so the image is never stretched (see
        src/modules/crop_geometry.py). A pre-v3 crop (not migrated yet)
        keeps its old meaning. None if there's no sensor mode yet."""
        mode = self._crop_mode()
        if not mode or not mode.get("crop_limits"):
            return None
        limits = tuple(int(v) for v in mode["crop_limits"])
        out_w = self.width or self.config.get("camera.width") or limits[2]
        out_h = self.height or self.config.get("camera.height") or limits[3]
        aspect = out_w / out_h
        crop = self.config.get("camera.crop_rect")
        if not crop_geometry.is_v3(crop):
            return crop_geometry.legacy_view_rect(crop, limits, aspect)
        rect = crop_geometry.view_rect(crop, limits)
        if abs(rect[2] / rect[3] - aspect) / aspect > crop_geometry.ASPECT_TOLERANCE:
            rect = crop_geometry.fit_aspect(rect, aspect, limits)
        return rect

    # ── View model v3: mode -> crop -> scale -> fps ─────────────────────────

    def _write_config_quietly(self, updates: dict) -> None:
        """Save keys the module derives itself (inside _configure_camera)
        without Config.set_many, whose configure_module() call would
        reconfigure the camera from inside its own configure; then tell the
        controller, which takes the module's config as its target."""
        with self.config._lock:
            for key, value in updates.items():
                parts = key.split(".")
                node = self.config.config
                for part in parts[:-1]:
                    node = node.setdefault(part, {})
                node[parts[-1]] = value
        self.config.save_active()
        self.logger.info(f"Camera view: saved {sorted(updates)}")
        comm = getattr(self, "communication", None)
        if comm is not None:
            try:
                comm.send_status({"type": "module_config_updated",
                                  "config": self.config.get_all()})
            except Exception as e:  # noqa: BLE001 -- not connected yet: sent on reconnect
                self.logger.debug(f"Camera view: controller not told yet ({e})")

    def _resolve_mode_index(self) -> int:
        n = len(self.sensor_modes)
        if self._preview_mode_index is not None:
            return max(0, min(int(self._preview_mode_index), n - 1))
        raw = self.config.get("camera.sensor_mode_index")
        if raw is None or raw == "":
            idx = crop_geometry.pick_default_mode(self.sensor_modes, self.fps)
            self.logger.info(f"No sensor mode set: using mode {idx}")
            self._write_config_quietly({"camera.sensor_mode_index": idx})
            return idx
        return max(0, min(int(raw), n - 1))

    def _resolve_view(self) -> None:
        """Set self.width/height (and the preview size) from the crop and
        output scale. Migrates a pre-v3 config to the v3 crop of the view it
        records today; re-derives the stored size only when it no longer
        suits the crop, so alignment never nudges an existing size."""
        limits = tuple(int(v) for v in self.mode["crop_limits"])
        mode_size = tuple(int(v) for v in self.mode["size"])
        scale = float(self.config.get("camera.output_scale") or 1.0)
        if self._preview_mode_index is not None:
            # Editor preview of another mode: its whole view, undistorted,
            # no wider than 1920 (buffers), nothing saved.
            s = min(scale, 1920 / mode_size[0])
            self.width, self.height = crop_geometry.output_size(limits, limits, mode_size, s)
        else:
            crop = self.config.get("camera.crop_rect")
            updates = {}
            if not crop_geometry.is_v3(crop):
                crop, scale = crop_geometry.migrate_view(
                    crop, self.config.get("camera.width"), self.config.get("camera.height"),
                    limits, mode_size)
                updates.update({"camera.crop_rect": crop, "camera.output_scale": scale})
                self.logger.info(f"Camera view migrated to v3: crop {crop}, scale {scale}")
            rect = crop_geometry.view_rect(crop, limits)
            w, h = self.config.get("camera.width"), self.config.get("camera.height")
            if not crop_geometry.size_fits(w, h, rect, limits, mode_size):
                w, h = crop_geometry.output_size(rect, limits, mode_size, scale)
                updates.update({"camera.width": w, "camera.height": h})
                self.logger.info(f"Output size {w}x{h} (crop {rect[2]}x{rect[3]} at {scale:g})")
            if updates:
                self._write_config_quietly(updates)
            self.width, self.height = int(w), int(h)
        _ls = min(1.0, 640 / max(self.width, self.height))
        self.lores_width = max(2, int(self.width * _ls) // 2 * 2)
        self.lores_height = max(2, int(self.height * _ls) // 2 * 2)

    def _camera_caps(self) -> tuple:
        """(max pixel rate, max fps) per camera; (None, None) = no caps.
        dual_camera overrides via _limits()."""
        limits = getattr(self, "_limits", None)
        if callable(limits):
            return limits()
        return (self.config.get("camera._max_pixel_rate"), self.config.get("camera._max_fps"))

    def _restart_camera_stream(self) -> None:
        """Reconfigure the camera from config (stopping and restarting the
        preview stream around it), as a restart-class config change does."""
        if self.picam2 is None:
            return
        if self.is_streaming:
            self._restarting_stream = True
            try:
                self.stop_streaming()
                time.sleep(0.5)
                self._configure_camera()
                self.start_streaming()
            finally:
                self._restarting_stream = False
        else:
            self._configure_camera()

    @command()
    def set_camera_view(self, sensor_mode_index=None, crop_rect=None,
                        output_scale=None, fps=None, aspect: str | None = None) -> dict:
        """Save the image set in the view editor, all together: sensor mode,
        crop (``{"x", "y", "width", "height"}`` in sensor pixels, or null /
        ``{"full": true}`` for the mode's whole view), output scale (0-1],
        frame rate. Output width/height follow (crop in mode pixels x scale).
        A FrameSync client keeps its pinned mode and fps. Refused while
        recording, or over the mode's / this Pi's limits."""
        if self._recording_active():
            return self._crop_error("Can't change the view while recording -- stop the recording first")
        if not self.sensor_modes:
            return self._crop_error("Sensor modes not available yet")
        client = self.config.get("camera.sync_mode") == "client"
        try:
            idx = int(self.config.get("camera.sensor_mode_index") or 0)
            if sensor_mode_index is not None and not client:
                idx = int(sensor_mode_index)
            if not 0 <= idx < len(self.sensor_modes):
                return self._crop_error(f"No sensor mode {idx}")
            mode = self.sensor_modes[idx]
            limits = tuple(int(v) for v in mode["crop_limits"])
            mode_size = tuple(int(v) for v in mode["size"])

            aspect_key = aspect or (crop_rect.get("aspect") if isinstance(crop_rect, dict) else None) or "free"
            if aspect_key not in crop_geometry.ASPECT_PRESETS:
                aspect_key = "free"
            if not crop_rect or crop_rect.get("full"):
                rect = limits
            else:
                raw = tuple(float(crop_rect[k]) for k in ("x", "y", "width", "height"))
                if not all(map(math.isfinite, raw)):
                    raise ValueError("crop values must be finite")
                rect = crop_geometry.intersect(tuple(round(v) for v in raw), limits)
                if rect is None:
                    return self._crop_error(
                        f"The crop is outside this mode's view or under "
                        f"{crop_geometry.MIN_CROP_PX} px")
            crop = crop_geometry.rect_to_crop(rect, limits, aspect_key)

            scale = float(output_scale if output_scale is not None
                          else self.config.get("camera.output_scale") or 1.0)
            if not 0 < scale <= 1:
                return self._crop_error("Output scale must be over 0 and at most 100 %")
            out_w, out_h = crop_geometry.output_size(rect, limits, mode_size, scale)

            new_fps = float(self.config.get("camera.fps") or 30)
            if fps is not None and not client:
                new_fps = float(fps)
            if not new_fps > 0:
                return self._crop_error("The frame rate must be over 0")
        except (TypeError, ValueError, KeyError) as e:
            return self._crop_error(f"Invalid view: {e}")
        # Over the mode's maximum or this Pi's per-camera limit: clamp to it.
        asked = new_fps
        new_fps = min(new_fps, math.floor(float(mode["fps"]) * 10) / 10)
        new_fps = capped_fps(out_w, out_h, new_fps, *self._camera_caps())
        clamped = new_fps < asked
        if clamped:
            self.logger.warning(
                f"View: {asked:g} fps is over the limit at {out_w}x{out_h}; "
                f"clamped to {new_fps:g} fps")

        # The camera may be showing a previewed mode: drop that without a
        # restart when it is the mode being saved (the save restarts it).
        if self._preview_mode_index is not None and self._preview_mode_index == idx:
            self._preview_mode_index = None
            self._crop_editing = False
            timer, self._crop_editing_timer = self._crop_editing_timer, None
            if timer is not None:
                timer.cancel()
        else:
            self._end_crop_editing(restore=True)

        fps_value = int(new_fps) if float(new_fps).is_integer() else new_fps
        changed = self.config.set_many({
            "camera.sensor_mode_index": idx,
            "camera.crop_rect": crop,
            "camera.output_scale": round(scale, 4),
            "camera.width": out_w,
            "camera.height": out_h,
            "camera.fps": fps_value,
        })
        if not changed:
            # Nothing new, but the editor's full-view ScalerCrop must go.
            target = self._target_scaler_crop()
            if target is not None and self.picam2 is not None and self.is_streaming:
                try:
                    self.picam2.set_controls({"ScalerCrop": target})
                except Exception as e:  # noqa: BLE001
                    self.logger.error(f"Could not restore the view: {e}")
        self.communication.send_status({
            "type": "camera_crop_updated",
            "crop_rect": self.config.get("camera.crop_rect"),
            "width": out_w,
            "height": out_h,
            "config": self.config.get_all(),
        })
        out = {"result": "success", "width": out_w, "height": out_h, "fps": fps_value}
        if clamped:
            out["clamped_from_fps"] = asked
        return out


    @command()
    def set_crop_editing(self, enabled: bool = True, mode_index: int | None = None) -> dict:
        """Show the sensor mode's whole field of view on the preview while
        the crop editor is open, so a crop can be drawn anywhere, not just
        inside the current one. The full view is squeezed into the output's
        aspect ratio; the editor displays the snapshot at the field of
        view's own aspect (`fov` in the reply) to undo that. Reverts by
        itself after CROP_EDITING_TIMEOUT_S unless refreshed (the editor
        re-sends every 30 s), so a closed browser can't leave it on.
        Refused while recording."""
        if not enabled:
            self._end_crop_editing(restore=True)
            self.communication.send_status({"type": "crop_editing", "enabled": False})
            return {"result": "success"}
        if self._recording_active():
            return self._crop_editing_error(
                "Can't edit the crop while recording -- stop the recording first")
        if self.picam2 is None or not self.is_streaming:
            return self._crop_editing_error("Camera preview isn't running")
        if mode_index is not None and self.sensor_modes:
            try:
                want = int(mode_index)
            except (TypeError, ValueError):
                return self._crop_editing_error(f"No sensor mode {mode_index!r}")
            if not 0 <= want < len(self.sensor_modes):
                return self._crop_editing_error(f"No sensor mode {want}")
            saved = int(self.config.get("camera.sensor_mode_index") or 0)
            preview = None if want == saved else want
            if preview != self._preview_mode_index:
                self._preview_mode_index = preview
                self.logger.info(f"View editor: showing sensor mode {want}")
                self._restart_camera_stream()
        mode = self._crop_mode()
        if not mode or not mode.get("crop_limits"):
            return self._crop_editing_error("Sensor modes not available yet")
        limits = tuple(int(v) for v in mode["crop_limits"])
        try:
            self.picam2.set_controls({"ScalerCrop": limits})
        except Exception as e:
            return self._crop_editing_error(f"Could not show the full view: {e}")
        self._crop_editing = True
        if self._crop_editing_timer is not None:
            self._crop_editing_timer.cancel()
        self._crop_editing_timer = threading.Timer(
            self.CROP_EDITING_TIMEOUT_S, self._end_crop_editing, kwargs={"restore": True})
        self._crop_editing_timer.daemon = True
        self._crop_editing_timer.start()

        crop = self.config.get("camera.crop_rect")
        crop = crop if isinstance(crop, dict) else {}
        norm = None
        if crop:
            try:
                norm = (crop_geometry.legacy_to_normalised(crop, limits)
                        if "preview_width" in crop else
                        {k: crop[k] for k in ("x", "y", "width", "height")})
            except (ValueError, TypeError, KeyError):
                norm = None
        sync_mode = self.config.get("camera.sync_mode", "none")
        max_rate, max_fps = self._camera_caps()
        self.communication.send_status({
            "type": "crop_editing",
            "enabled": True,
            # View model v3: what the editor edits (sensor pixels).
            "limits": list(limits),
            "mode_index": self._active_mode_index,
            "saved_mode_index": self.config.get("camera.sensor_mode_index"),
            "crop": self.config.get("camera.crop_rect"),
            "output_scale": self.config.get("camera.output_scale") or 1.0,
            "fps": self.config.get("camera.fps"),
            "sync_mode": sync_mode,
            "caps": {"max_pixel_rate": max_rate, "max_fps": max_fps},
            "fov": [limits[2], limits[3]],
            "mode_size": list(mode["size"]),
            "output": [self.width, self.height],
            "base": [crop.get("base_width") or self.width,
                     crop.get("base_height") or self.height],
            "crop_rect": norm,
            "aspect": crop.get("aspect", "free"),
        })
        return {"result": "success"}


    def _crop_editing_error(self, message: str) -> dict:
        self.logger.warning(f"Crop editing: {message}")
        self.communication.send_status(
            {"type": "crop_editing", "enabled": False, "error": message})
        return {"result": "error", "error": message}


    def _end_crop_editing(self, restore: bool = True) -> None:
        """Leave crop-editing mode, putting the configured view back."""
        timer, self._crop_editing_timer = self._crop_editing_timer, None
        if timer is not None:
            timer.cancel()
        if not self._crop_editing:
            return
        self._crop_editing = False
        if self._preview_mode_index is not None:
            # A previewed mode: back to the configured one.
            self._preview_mode_index = None
            if restore:
                try:
                    self._restart_camera_stream()
                except Exception as e:  # noqa: BLE001
                    self.logger.error(f"Could not restore the sensor mode after editing: {e}")
            return
        if restore and self.picam2 is not None:
            target = self._target_scaler_crop()
            if target is not None:
                try:
                    self.picam2.set_controls({"ScalerCrop": target})
                except Exception as e:
                    self.logger.error(f"Could not restore the crop after editing: {e}")


    @command()
    def trigger_autofocus(self):
        """Trigger a one-shot autofocus cycle (IMX708 / Camera Module 3 only)."""
        if not self.has_autofocus:
            return {"result": "error", "output": "Camera does not support autofocus"}
        if not self.picam2.started:
            return {"result": "error", "output": "Camera is not running"}
        try:
            self.picam2.set_controls({"AfMode": 1, "AfTrigger": 0})  # Auto + Start
            return {"result": "success"}
        except Exception as e:
            self.logger.error(f"trigger_autofocus error: {e}")
            return {"result": "error", "output": str(e)}


    def get_health(self) -> dict:
        """Extend base health with wall/monotonic offset for SensorTimestamp alignment."""
        health = super().get_health()
        health["wall_mono_offset_s"] = time.time() - time.monotonic()
        return health


    def _ae_tuning_controls(self) -> dict:
        """AGC bias/metering controls shared by the live and full-configure
        paths. Effective only while AeEnable is true; inert otherwise, so it is
        safe to include unconditionally."""
        return {
            "ExposureValue": float(self.config.get("camera.exposure_value", 0.0)),
            "AeMeteringMode": self._AE_METERING_MAP.get(
                self.config.get("camera.ae_metering_mode", "centre_weighted"), 0
            ),
            "AeConstraintMode": self._AE_CONSTRAINT_MAP.get(
                self.config.get("camera.ae_constraint_mode", "normal"), 0
            ),
            "AeExposureMode": self._AE_EXPOSURE_MAP.get(
                self.config.get("camera.ae_exposure_mode", "normal"), 0
            ),
        }

    def _configure_module_extra(self, updated_keys) -> None:
        """Hook: subclass-specific config handling, called first in
        configure_module_special (before the shared camera restart-vs-live-controls
        branching below). Default: no-op."""
        pass


    def configure_module_special(self, updated_keys: list | None):
        """Shared restart-vs-live-controls config handling for every camera module."""
        self._configure_module_extra(updated_keys)

        if self.picam2 is None:
            # Nothing to (re)configure -- avoid a confusing AttributeError-shaped
            # log line from the picam2 calls below. Config is still saved by the
            # generic config path; it just can't be applied to hardware that
            # isn't there. _check_picam() keeps reporting why on every readiness
            # check until a sensor is connected and the module restarted.
            self.logger.info(
                f"Config changed but no camera hardware present "
                f"({self._hardware_fault_reason()}) -- nothing to apply"
            )
            return

        # Never reconfigure the camera mid-recording. _configure_camera()
        # builds a fresh self.main_encoder while the recording encoder keeps
        # running, so the later stop_encoder(self.main_encoder) raises
        # "Encoder already stopped", the final segment is never staged and the
        # orphaned encoder writes on. The new value is already saved; the
        # restart waits for the stop (on_recording_stopped).
        restart_keys = self._CAMERA_RESTART_KEYS.intersection(updated_keys or [])
        if restart_keys and self._recording_active():
            self._deferred_restart_keys |= restart_keys
            self.logger.warning(
                f"Recording in progress -- camera restart for {sorted(restart_keys)} "
                f"deferred until it stops (live controls still applied)")
            updated_keys = [k for k in updated_keys if k not in restart_keys]

        if self.is_streaming:
            self._restarting_stream = bool(
                updated_keys and self._CAMERA_RESTART_KEYS.intersection(updated_keys)
            )

            if self._restarting_stream:
                self.logger.info("Restarting stream to apply new configuration")
                self.stop_streaming()
                time.sleep(1)
                try:
                    self._configure_camera()
                    self.logger.info("Camera reconfigured successfully")
                except Exception as e:
                    self.logger.error(f"Error restarting streaming: {e}")

                try:
                    self.logger.info("Restarting stream with new settings")
                    self.start_streaming()
                    self.logger.info("Streaming restarted")
                except Exception as e:
                    self.logger.error(f"Error restarting streaming: {e}")

            self._restarting_stream = False

            _cb_keys = {"camera.monochrome", "camera.overlay_timestamp", "module.name"}
            if _cb_keys.intersection(updated_keys or []):
                self._cache_frame_config()

            fps = self.config.get("camera.fps", 25)
            # Keep self.fps current even though fps is applied live via set_controls
            # below rather than through a full _configure_camera() restart — other
            # code (dropped-frame CSV math, subclass tracking-rate decimation) reads
            # self.fps and would otherwise see a stale value from the last restart.
            if fps != self.fps and hasattr(self, "_cadence_window"):
                # mixed old/new inter-frame deltas would spike the cadence CV
                self._cadence_window.clear()
                self._cadence_dropped = 0
            self.fps = fps
            if self.config.get("camera.manual_exposure", False):
                exposure_time = self.config.get("camera.exposure_time", 10000)
            else:
                exposure_time = int(1_000_000 / fps)

            ae_enabled = bool(self.config.get("camera.ae_enable", False))
            sync_mode_str = self.config.get("camera.sync_mode", "none")
            if sync_mode_str in ("server", "client") and self.config.get("camera.sync_lock_exposure", False):
                ae_enabled = False  # sync lock overrides auto-gain to keep synced cameras' brightness matched

            live_controls = {
                "Brightness": self.config.get("camera.brightness"),
                "Contrast": self.config.get("camera.contrast", 1.0),
                "Sharpness": self.config.get("camera.sharpness", 1.0),
                "NoiseReductionMode": self._NR_MODE_MAP.get(
                    self.config.get("camera.noise_reduction_mode", "fast"), 1
                ),
                "FrameRate": fps,
                "AeEnable": ae_enabled,
            }
            live_controls.update(self._ae_tuning_controls())
            live_controls.update(self._saturation_controls())
            if not ae_enabled:
                live_controls["AnalogueGain"] = self.config.get("camera.gain", 1)
                live_controls["ExposureTime"] = exposure_time
            if self.has_autofocus:
                _AF_MODE_MAP = {"manual": 0, "auto": 1, "continuous": 2}
                af_mode_str = self.config.get("camera.autofocus_mode", "manual")
                af_mode = _AF_MODE_MAP.get(af_mode_str, 0)
                live_controls["AfMode"] = af_mode
                if af_mode == 0:
                    live_controls["LensPosition"] = float(self.config.get("camera.lens_position", 0.0))

            if "camera.crop_rect" in (updated_keys or []):
                # Always explicit: a cleared crop must go back to the default
                # centred view (not the mode's full area, which stretches
                # when the aspects differ), and omitting ScalerCrop would
                # leave the previous rectangle in effect.
                scaler_crop = self._target_scaler_crop()
                if scaler_crop is not None:
                    live_controls["ScalerCrop"] = scaler_crop

            try:
                self.picam2.set_controls(live_controls)
            except Exception as e:
                self.logger.error(f"Error applying live camera controls {live_controls}: {e}")

        elif not self.is_streaming:
            try:
                self._configure_camera()
                self.logger.info("Camera reconfigured successfully (not streaming)")
            except Exception as e:
                self.logger.error(f"Error reconfiguring camera: {e}")


    def _cache_frame_config(self) -> None:
        """Cache config values that are read on every capture callback.

        Called once at startup and again whenever relevant config keys change,
        so the pre_callback never pays the dict-traversal cost per frame.
        """
        # Monochrome is done by the ISP (Saturation 0) where the camera has
        # that control; only otherwise in software on every frame, which cost
        # ~8 ms a 2304x1296 frame (two full-frame colour conversions) and
        # dropped a dual_camera Pi's camera to 25 fps (2026-12-11).
        self._cb_monochrome        = (self.config.get("camera.monochrome") is True
                                      and not self._isp_saturation_supported())
        self._cb_overlay_timestamp = self.config.get("camera.overlay_timestamp", True)
        self._cb_flip_code = None
        self._cb_rotation = getattr(self, "_rotation", 0)
        self._cb_module_name = self.facade.get_module_name() if hasattr(self, 'facade') else None
        self._cb_throughput_log_secs = self.config.get("recording.camera_throughput_log_secs", 60.0)
        # Clear layout caches so _apply_timestamp recomputes font_scale for the new text width
        self._ts_layout_main  = None
        self._ts_layout_lores = None

    # The CSV file has a 1 MiB write buffer (~3.5 min of rows at 30 fps):
    # push it to the OS every second so a killed or restarted process
    # (watchdog, crash, systemctl kill) keeps its timestamps, and to disk
    # every 10 s for power loss. Before this a killed camera left its
    # video with an empty timestamps CSV.
    _CSV_OS_FLUSH_S = 1.0
    _CSV_FSYNC_S = 10.0

    def _csv_flush_worker(self) -> None:
        """Drain _csv_row_buffer every 50 ms until stopped; flush the file
        to the OS every _CSV_OS_FLUSH_S and fsync every _CSV_FSYNC_S."""
        last_flush = last_sync = time.monotonic()
        while not self._csv_flush_stop.wait(0.05):
            self._drain_csv_buffer()
            now = time.monotonic()
            if now - last_flush >= self._CSV_OS_FLUSH_S:
                last_flush = now
                sync = now - last_sync >= self._CSV_FSYNC_S
                if sync:
                    last_sync = now
                self._flush_csv_file(sync)
        self._drain_csv_buffer()  # final flush after stop

    def _flush_csv_file(self, sync: bool) -> None:
        f = self._timestamp_csv_file
        if f is None:
            return
        try:
            f.flush()
            if sync:
                os.fsync(f.fileno())
        except (OSError, ValueError) as e:     # ValueError: closed meanwhile
            self.logger.warning(f"CSV file flush error: {e}")

    def _drain_csv_buffer(self) -> None:
        if self._timestamp_csv_writer is None:
            return
        buf = self._csv_row_buffer
        try:
            while buf:
                self._timestamp_csv_writer.writerow(buf.popleft())
        except Exception as e:
            self.logger.warning(f"CSV flush error: {e}")

    def _start_picam(self) -> None:
        """picam2.start(), stamping the time for _camera_wedged()."""
        self.picam2.start()
        self._camera_started_mono = time.monotonic()

    def _camera_wedged(self) -> bool:
        """True when the started camera has delivered no frame for _WEDGE_S
        (or none at all since a start at least that long ago).

        libcamera 0.5.2 wedges a FrameSync client that starts while its server
        is down or restarting (`Camera frontend has timed out!`), and a later
        picam2.stop() then freezes the interpreter with the GIL held, so
        nothing but the systemd watchdog gets it back (camera_0fcc,
        2026-10-23). The timeout message only reaches libcamera's stderr, so
        missing frames are the signal."""
        started = getattr(self, "_camera_started_mono", None)
        if started is None:
            return False
        now = time.monotonic()
        wedge_s = max(3.0, 10.0 / max(float(self.fps or 1), 0.1))
        if now - started < wedge_s:
            return False
        last = getattr(self, "_last_frame_mono", None)
        return last is None or last < started or now - last > wedge_s

    def _watchdog_alive(self) -> tuple[bool, str | None]:
        """Also catch a camera that wedges with no config change to notice it
        (a FrameSync client whose server restarted under it -- APA rig fleet
        update, 2026-10-23: no livestream for 3.5 min until a set_config
        happened to arrive). Polled by the keep-alive thread every ~20 s."""
        picam2 = getattr(self, "picam2", None)
        if (picam2 is not None and getattr(picam2, "started", False)
                and self._camera_wedged() and not self._recording_active()):
            self._restart_service_for_wedged_camera()
        return super()._watchdog_alive()

    def _restart_service_for_wedged_camera(self) -> None:
        """Exit so systemd (Restart=always, RestartSec=10) restarts the
        service: ~13 s back, against ~60 s for the watchdog after a frozen
        stop(). The new config was saved before configure_module() ran, so
        the module comes back with it."""
        self.logger.error(
            "Camera has stopped delivering frames (libcamera "
            "wedged, e.g. a FrameSync client whose server was restarting) -- "
            "restarting the service instead of stopping the camera, which "
            "would freeze")
        logging.shutdown()
        os._exit(1)

    def _sync_role_switch_needs_restart(self) -> bool:
        """True when the FrameSync role about to be applied differs from one
        this process already ran. libcamera (0.7.1 and 0.8.0) keeps the sync
        socket it opened for the first role: a client switched to server
        logs "Send packet" but nothing reaches its clients (rig 2026-12-11,
        twice), so a role change needs a fresh process. Never mid-recording
        (restart keys are deferred to the stop anyway)."""
        role = self.config.get("camera.sync_mode", "none")
        if role not in ("server", "client") or self._recording_active():
            return False
        return bool(self._sync_roles_used - {role})

    def _restart_service_for_sync_role(self) -> None:
        """Exit for a systemd restart (~13 s); the new role is already saved,
        so the module comes back with it."""
        self.logger.warning(
            f"FrameSync role changed {sorted(self._sync_roles_used)} -> "
            f"{self.config.get('camera.sync_mode')}: restarting the service "
            "(libcamera keeps the old role's socket, so a switched server "
            "would send nothing)")
        logging.shutdown()
        os._exit(1)

    @staticmethod
    def _split_orientation(hflip: bool, vflip: bool, rotation: int) -> tuple[bool, bool, int]:
        """(ISP hflip, ISP vflip, software rotation) for the configured flips
        and rotation. 180° becomes an ISP hflip+vflip, combined with the
        user's flips by XOR; 90°/270° need a transpose the ISP can't do, so
        they stay in software."""
        if rotation == 180:
            return (not hflip, not vflip, 0)
        return (hflip, vflip, rotation)

    @property
    def camera_index(self) -> int:
        """Camera connector: Module.instance_index on a dual_camera Pi, else 0."""
        return getattr(self, "instance_index", None) or 0

    @property
    def stream_port(self) -> int:
        """MJPEG preview port: 8080, 8081 for camera 1 of a dual_camera Pi.
        The frontend derives the same from the module ID (streamUrls.js)."""
        return 8080 + self.camera_index

    def _apply_camera_limits(self) -> None:
        """Hook for a camera type with its own caps, run in _configure_camera
        after the sensor-mode clamps (self.width/height/fps set). No-op here."""

    def _configure_camera(self):
        """Configure the camera with current settings — shared by every camera variant."""
        try:
            self.logger.info("Configure camera called")

            if self._sync_role_switch_needs_restart():
                self._restart_service_for_sync_role()
                return

            if self.picam2.started:
                if self._camera_wedged() and not self._recording_active():
                    self._restart_service_for_wedged_camera()
                    return
                self.picam2.stop()

            # Clear stale frame so reconnecting clients wait for fresh data
            # rather than receiving the last frame from the old configuration.
            self.monitor_stream.clear_frame()

            self.fps = self.config.get("camera.fps", 25)
            # Null on a fresh config: _resolve_view derives them below.
            self.width = self.config.get("camera.width") or 1280
            self.height = self.config.get("camera.height") or 720
            # Fit the preview stream inside 640x640 at the output's aspect
            # (landscape outputs are unchanged: 1920x1080 -> 640x360); a
            # portrait crop output would otherwise get a 640-wide, very tall
            # preview.
            _ls = min(1.0, 640 / max(self.width, self.height))
            self.lores_width = max(2, int(self.width * _ls) // 2 * 2)
            self.lores_height = max(2, int(self.height * _ls) // 2 * 2)
            # Only throttle the preview stream for high-fps cameras.  When camera
            # fps is close to _STREAM_FPS the fixed interval skips nearly every other
            # frame (e.g. 25 fps camera with 41.7 ms interval → ~12.5 fps stream).
            self._stream_interval_s = self._preview_interval_s()

            # Sensor mode: previewed in the view editor, else configured (a
            # fresh config has none: pick the widest view reaching the fps).
            mode_index = self._resolve_mode_index()
            self.mode = self.sensor_modes[mode_index]
            self._active_mode_index = mode_index
            # Crop + scale -> output size (plans/camera-mode-crop-model.md).
            self._resolve_view()

            # Clamp fps to the selected mode's maximum
            max_fps = float(self.mode.get("fps", float("inf")))
            if self.fps > max_fps:
                self.logger.warning(
                    f"Requested fps {self.fps} exceeds sensor mode {mode_index} "
                    f"max {max_fps:.1f}fps — clamping."
                )
                self.fps = max_fps

            # Clamp output size to the selected mode's maximum output dimensions
            max_w, max_h = self.mode["size"]
            if self.width > max_w or self.height > max_h:
                self.logger.warning(
                    f"Requested output {self.width}×{self.height} exceeds sensor mode {mode_index} "
                    f"max {max_w}×{max_h} — clamping."
                )
                self.width = min(self.width, max_w)
                self.height = min(self.height, max_h)
                self.lores_width = int(self.width / 2)
                self.lores_height = int(self.height / 2)

            # A type's own caps (dual_camera: what two cameras on one Pi
            # hold); may lower self.fps. The preview throttle follows it.
            self._apply_camera_limits()
            self._stream_interval_s = self._preview_interval_s()

            sensor = {"output_size": self.mode["size"], "bit_depth": self.mode["bit_depth"]}
            main = {"size": (self.width, self.height), "format": "RGB888"}
            lores = {"size": (self.lores_width, self.lores_height), "format": "RGB888"}
            if self.config.get("camera.manual_exposure", False):
                exposure_time = self.config.get("camera.exposure_time", 10000)
            else:
                exposure_time = int(1_000_000 / self.fps)

            ae_enabled = bool(self.config.get("camera.ae_enable", False))

            controls = {
                "FrameRate": self.fps,
                "Brightness": self.config.get("camera.brightness"),
                "Contrast": self.config.get("camera.contrast", 1.0),
                "Sharpness": self.config.get("camera.sharpness", 1.0),
                "NoiseReductionMode": self._NR_MODE_MAP.get(
                    self.config.get("camera.noise_reduction_mode", "fast"), 1
                ),
                "AeEnable": ae_enabled,
            }
            controls.update(self._ae_tuning_controls())
            controls.update(self._saturation_controls())
            if not ae_enabled:
                controls["AnalogueGain"] = self.config.get("camera.gain")
                controls["ExposureTime"] = exposure_time

            if self.has_autofocus:
                _AF_MODE_MAP = {"manual": 0, "auto": 1, "continuous": 2}
                af_mode_str = self.config.get("camera.autofocus_mode", "manual")
                af_mode = _AF_MODE_MAP.get(af_mode_str, 0)
                controls["AfMode"] = af_mode
                if af_mode == 0:  # Manual — set fixed lens position
                    controls["LensPosition"] = float(self.config.get("camera.lens_position", 0.0))

            sync_mode_str = self.config.get("camera.sync_mode", "none")
            from libcamera import controls as lc
            if sync_mode_str in ("server", "client"):
                controls["SyncMode"] = (
                    lc.rpi.SyncModeEnum.Server
                    if sync_mode_str == "server"
                    else lc.rpi.SyncModeEnum.Client
                )
                self._sync_roles_used = self._sync_roles_used | {sync_mode_str}
                self.logger.info(f"Camera sync mode: {sync_mode_str}")
                if self.config.get("camera.sync_lock_exposure", False):
                    controls["AeEnable"] = False
                    controls["AnalogueGain"] = self.config.get("camera.gain")
                    controls["ExposureTime"] = exposure_time
                    self.logger.info("AEC disabled (sync_lock_exposure)")
                if self.config.get("camera.sync_lock_awb", False):
                    controls["AwbEnable"] = False
                    self.logger.info("AWB disabled (sync_lock_awb)")
            else:
                controls["SyncMode"] = lc.rpi.SyncModeEnum.Off

            # Always set explicitly (saved crop, or the default centred view):
            # never rely on whatever ScalerCrop the pipeline last had.
            self._crop_editing = False
            scaler_crop = self._target_scaler_crop()
            if scaler_crop is not None:
                controls["ScalerCrop"] = scaler_crop

            if self.config.get("camera.monochrome") is True:
                self.logger.info(
                    "Camera configured for grayscale - "
                    + ("in the ISP (Saturation 0)" if self._isp_saturation_supported()
                       else "converting every frame in software (no Saturation control)"))

            # Apply hflip/vflip via hardware Transform so the ISP handles it at
            # zero Python CPU cost — no cv2.flip() on every frame.
            from libcamera import Transform
            hflip = self.config.get("camera.hflip", False) is True
            vflip = self.config.get("camera.vflip", False) is True
            rotation = int(self.config.get("camera.rotation", 0))
            if rotation not in (0, 90, 180, 270):
                rotation = 0
            self._rotation_logged = False  # reset so post_callback logs the first rotated frame
            # hflip/vflip are supported by the ISP. 180° is exactly hflip+vflip,
            # so it goes to the ISP too (XOR with the user's flips): rotating a
            # 1000x1000 frame with np.rot90 on the capture thread, plus the
            # preview copy, cost the APA camera several ms a frame (2026-11-10).
            # 90°/270° stay in the frame callback because the ISP drops the
            # transpose component of rot90/rot270, producing a plain flip
            # instead of a true rotation.
            if rotation == 180:
                self.logger.info("Rotation 180° done in the ISP (hflip+vflip)")
            hflip, vflip, rotation = self._split_orientation(hflip, vflip, rotation)
            self._rotation = rotation
            transform = Transform(hflip=hflip, vflip=vflip)
            if hflip or vflip:
                self.logger.info(f"Hardware transform: hflip={hflip} vflip={vflip}")
            if rotation:
                self.logger.info(f"Software rotation: {rotation}°")

            self.logger.info(f"Sensor stream set to size {self.width},{self.height} and bit depth {self.mode['bit_depth']} to target {self.fps}fps.")

            config = self.picam2.create_video_configuration(
                main=main,
                lores=lores,
                sensor=sensor,
                controls=controls,
                transform=transform,
                buffer_count=self._BUFFER_COUNT,
            )
            self.picam2.configure(config)

            self.picam2.pre_callback = self._timed_precallback
            self.picam2.post_callback = self._timed_post_callback

            bitrate = self.config.get("camera.bitrate_mb", self._DEFAULT_BITRATE_MB) * 1_000_000
            self.main_encoder = H264Encoder(bitrate=bitrate)
            self.lores_encoder = H264Encoder(bitrate=bitrate / 10)

            # Invalidate cached timestamp layout on resolution change
            for attr in ("_ts_layout_main", "_ts_layout_lores"):
                if hasattr(self, attr):
                    setattr(self, attr, None)

            self._cache_frame_config()
            self.logger.info(f"Camera configured successfully at {self.fps}fps")
            return True

        except Exception as e:
            self.logger.error(f"Error configuring camera: {e}")
            # Always rebuild encoders even on failure, so a subsequent recording
            # start doesn't hit a missing main_encoder/lores_encoder attribute.
            bitrate = self.config.get("camera.bitrate_mb", self._DEFAULT_BITRATE_MB) * 1_000_000
            self.main_encoder = H264Encoder(bitrate=bitrate)
            self.lores_encoder = H264Encoder(bitrate=bitrate / 10)
            return False


    """Segment Oriented Recording (to manage long recordings)"""
    def _start_next_recording_segment(self) -> bool:
        # Defensive, not just belt-and-braces: recording.py's segment-rotation
        # timer doesn't check whether the initial start actually succeeded
        # (see _start_new_recording's own guard above), so this can still be
        # reached against a hardware-less camera.
        if self.picam2 is None:
            reason = self._hardware_fault_reason()
            self.logger.error(f"Cannot start next segment: {reason}")
            return False
        self._start_new_video_segment()
        return True


    def _open_timestamp_csv(self, video_filename: str) -> None:
        """Open a per-frame timestamp CSV sidecar alongside video_filename."""
        stem = os.path.splitext(video_filename)[0]
        self._current_csv_path = f"{stem}_timestamps.csv"
        self._timestamp_csv_file = open(self._current_csv_path, "w", newline="",
                                        buffering=1 << 20)  # 1 MiB write buffer
        self._timestamp_csv_writer = csv.writer(self._timestamp_csv_file)
        self._timestamp_csv_writer.writerow(self.BASE_CSV_COLUMNS + self.CSV_EXTRA_COLUMNS)
        self._frame_id = 0
        self._segment_dropped = 0
        self._throughput_last_log_s = 0.0
        self._throughput_last_frame_id = 0
        self._csv_prev_ns = None
        self._csv_row_buffer.clear()
        self._csv_flush_stop.clear()
        self._csv_flush_thread = threading.Thread(
            target=self._csv_flush_worker, daemon=True, name="csv-flush"
        )
        self._csv_flush_thread.start()
        self.facade.add_session_file(self._current_csv_path)

    def _close_timestamp_csv(self, stage: bool = True) -> str | None:
        """Flush, close, and (unless `stage` is False) stage the current
        timestamp CSV for export. Returns its path, or None if none was open."""
        path = None
        if self._timestamp_csv_file is not None:
            self._csv_flush_stop.set()
            if self._csv_flush_thread is not None:
                self._csv_flush_thread.join(timeout=5)
                self._csv_flush_thread = None
            self._drain_csv_buffer()
            self._timestamp_csv_file.flush()
            os.fsync(self._timestamp_csv_file.fileno())
            self._timestamp_csv_file.close()
            self._timestamp_csv_file = None
            self._timestamp_csv_writer = None
            if self._current_csv_path:
                path = self._current_csv_path
                if stage:
                    self.facade.stage_file_for_export(path)
                self._current_csv_path = None
        return path

    def _probe_encoded_frames(self, video_path: str) -> int | None:
        """Frames actually in the container, via ffprobe packet count.
        None if ffprobe is unavailable or the file isn't ready."""
        try:
            # Reads the whole segment (~1 GB): at idle I/O + CPU priority so it
            # can never starve the encoder writing the next one.
            prio = (["ionice", "-c3"] if shutil.which("ionice") else []) + \
                (["nice", "-n", "19"] if shutil.which("nice") else [])
            out = subprocess.run(
                prio + ["ffprobe", "-v", "error", "-select_streams", "v:0",
                        "-count_packets", "-show_entries", "stream=nb_read_packets",
                        "-of", "csv=p=0", video_path],
                capture_output=True, text=True, check=True, timeout=30,
            )
            for line in out.stdout.splitlines():
                if line.strip().isdigit():
                    return int(line.strip())
        except (OSError, subprocess.SubprocessError):
            return None
        return None

    def _write_recording_json(
        self, video_path: str, encoder_started_ns: int, encoder_stopped_ns: int,
        csv_rows_written: int, dropped_before_total: int,
    ) -> None:
        """A per-segment provenance sidecar written *before* any post-stop
        `.ts` remux, so `csv_rows_written` is the authoritative frame count a
        downstream aligner can trust regardless of what
        `_fix_positioning_timestamps` does to the container. See
        plans/multicam-frame-alignment-and-sync-provenance.md (A3)."""
        try:
            stem = os.path.splitext(video_path)[0]
            path = f"{stem}_recording.json"
            window_s = max(0.0, (encoder_stopped_ns - encoder_started_ns) / 1e9)
            encoded = self._probe_encoded_frames(video_path)
            payload = {
                "video_file": os.path.basename(video_path),
                "encoder_started_ns": int(encoder_started_ns),
                "encoder_stopped_ns": int(encoder_stopped_ns),
                "encoder_window_s": round(window_s, 6),
                "csv_rows_written": int(csv_rows_written),
                # Frames actually in the container (ffprobe packet count).
                # < csv_rows_written => the encoder dropped handed frames
                # (backpressure on a loaded sync-client camera); that gap is
                # what breaks video_compose's frame[i]==row[i] assumption.
                "encoded_frames": encoded,
                "deficit_vs_csv": (csv_rows_written - encoded
                                   if encoded is not None else None),
                "fps_target": self.fps,
                "sensor_model": self.sensor_model,
                # From the model name only: null = can't tell (HQ etc.).
                "ir_filter_removed": self.ir_filter_removed,
                "sync_mode": self.config.get("camera.sync_mode", "none"),
                "dropped_before_total": int(dropped_before_total),
                # Whether _stop_recording's ffmpeg -c copy -reset_timestamps
                # remux of every .ts (_fix_positioning_timestamps) is applied.
                "positioning_timestamps_remuxed": self.config.get(
                    "recording.fix_positioning_timestamps", True),
            }
            with open(path, "w") as f:
                json.dump(payload, f, indent=2)
            self.facade.add_session_file(path)
            self.facade.stage_file_for_export(path)
            self.logger.info(
                f"Wrote {os.path.basename(path)}: {csv_rows_written} rows, "
                f"encoder window {window_s:.3f}s")
        except Exception as e:
            self.logger.warning(f"Could not write recording.json for "
                                f"{os.path.basename(video_path)}: {e}")

    def _pre_create_first_segment(self, start_at: float) -> None:
        """Pre-create the video file and CSV before sleeping so that only
        start_encoder() needs to run at the scheduled start moment.

        Called by Recording._scheduled_start before the spin-wait.
        Any exception is caught by the caller and falls back to normal start.
        """
        filename = self._get_video_filename()
        self.logger.info(f"Pre-staging recording segment: {filename}")

        # Open the mpegts container — this is the slow step (~5–20 ms on Pi).
        file_output = SplittableOutput(PyavOutput(filename, format="mpegts"))

        self._prestaged_segment = {
            "filename":    filename,
            "file_output": file_output,
        }

        self.logger.info("Pre-staging complete")

    def _hardware_fault_reason(self) -> str:
        return self.hardware_fault or "No camera hardware detected"

    def _start_new_recording(self) -> bool:
        """Start a new recording session - set up SplittableOutput"""
        if self.picam2 is None:
            reason = self._hardware_fault_reason()
            self.logger.error(f"Cannot start recording: {reason}")
            self.facade.send_status({"type": "recording_start_failed", "error": reason})
            return False

        # A crop editor left open (e.g. as a scheduled session starts) must
        # not leave the full-view editing ScalerCrop on the recording.
        if getattr(self, "_crop_editing", False):
            self._end_crop_editing(restore=True)

        if self._prestaged_segment is not None:
            # Fast path: file and CSV were pre-created before the spin-wait.
            prestaged = self._prestaged_segment
            self._prestaged_segment = None
            filename = prestaged["filename"]
            self.logger.info(f"Using pre-staged segment: {filename}")
            self.current_video_segment = filename
            self.facade.add_session_file(filename)
            self.file_output = prestaged["file_output"]
            self.main_encoder.output = self.file_output
            self._open_timestamp_csv(filename)
        else:
            # Normal path (immediate start or pre-stage failed)
            filename = self._get_video_filename()
            self.logger.info(f"Starting recording with filename {filename}")
            self.current_video_segment = filename
            self.facade.add_session_file(filename)

            if not self.picam2.started:
                self._start_picam()
                time.sleep(0.1)

            self.file_output = SplittableOutput(PyavOutput(filename, format="mpegts"))
            self.main_encoder.output = self.file_output
            self._open_timestamp_csv(filename)

        # Start recording — this is the precise moment we want to align across cameras.
        # Cameras in sync mode have been running since module startup; we join the
        # existing phase state rather than resetting it with SyncFrames/sync_enable,
        # which would discard any accumulated phase convergence.
        self.picam2.start_encoder(self.main_encoder, name="main")
        self._encoder_start_ns = time.time_ns()
        self._segment_encoder_start_ns = self._encoder_start_ns
        self._encoder_active = True
        self.recording_start_time = time.time()
        return True


    def _get_video_filename(self) -> str:
        """Shorthand way to create a filename"""
        strtime = self.facade.get_utc_time(self.facade.get_segment_start_time())
        ext = self.config.get('recording.recording_filetype', 'ts')
        return f"{self.facade.get_filename_prefix()}_({self.facade.get_segment_id()}_{strtime}).{ext}"


    def _start_new_video_segment(self):
        """Start recording a new splittable output video segment."""
        # Capture the closing segment's stats before _open_timestamp_csv resets
        # the counters — a per-segment forensic record (frames actually
        # written, estimated drops, file size, wall clock) so a mid-session
        # module reboot / stall shows up as a gap in a greppable series
        # instead of having to be reconstructed from segment-id arithmetic.
        closing = self.current_video_segment
        closing_frames = self._frame_id
        closing_dropped = self._segment_dropped
        try:
            closing_bytes = os.path.getsize(closing) if closing else 0
        except OSError:
            closing_bytes = -1

        split_ns = time.time_ns()
        closing_start_ns = self._segment_encoder_start_ns
        self._segment_encoder_start_ns = split_ns

        self._close_timestamp_csv()

        self.last_video_segment = self.current_video_segment

        filename = self._get_video_filename()
        self.current_video_segment = filename
        self.facade.add_session_file(filename)
        self._open_timestamp_csv(filename)

        self.file_output.split_output(PyavOutput(filename, format="mpegts"))
        self.logger.info(
            f"Segment rotated: closed {os.path.basename(closing) if closing else '(none)'} "
            f"({closing_frames} frames, ~{closing_dropped} dropped, "
            f"{closing_bytes / 1e6:.1f} MB) → opened {os.path.basename(filename)}"
        )
        if closing:
            # Probe/write/stage the closed segment in the background, after
            # the split: an inline ffprobe of a ~1 GB segment takes ~14 s on an
            # SD card and starves capture.
            self._finalise_thread = threading.Thread(
                target=self._finalise_closed_segment,
                args=(closing, closing_start_ns, split_ns,
                      closing_frames, closing_dropped),
                daemon=True, name="segment-finalise",
            )
            self._finalise_thread.start()
        elif self.last_video_segment:
            self.facade.stage_file_for_export(self.last_video_segment)
        if not self._check_file_exists(filename):
            self.logger.warning(f"{filename} does not exist in recording folder!")


    def _finalise_closed_segment(self, video_path: str, start_ns: int,
                                 stop_ns: int, frames: int, dropped: int,
                                 settle_s: float = 1.0,
                                 max_wait_s: float = 30.0) -> None:
        """Off the rotation path: wait for picamera2 to finish with the
        closed file (split_output switches at the next keyframe, so it can
        grow briefly), write its _recording.json (idle-priority probe), then
        stage it for export -- staged last so export can't move it mid-probe."""
        try:
            deadline = time.monotonic() + max_wait_s
            last = -1
            while time.monotonic() < deadline:
                try:
                    size = os.path.getsize(video_path)
                except OSError:
                    break
                if size == last:
                    break
                last = size
                time.sleep(settle_s)
            self._write_recording_json(video_path, start_ns, stop_ns, frames, dropped)
        except Exception as e:
            self.logger.error(f"Finalising {os.path.basename(video_path)} failed: {e}")
        finally:
            self.facade.stage_file_for_export(video_path)

    def _join_segment_finalise(self, timeout: float = 120.0) -> None:
        """Wait for a rotation's background finalisation, so the closed
        segment is staged before a stop's export runs."""
        t = self._finalise_thread
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=timeout)

    def _fix_positioning_timestamps(self, filename: str) -> None:
        """Take an mp4/ts file produced by picamera2 SplittableOutput and reset positioning timestamps"""
        tmp_filename = f"{filename[:-3]}_formatted.ts"
        try:
            subprocess.run([
                "ffmpeg", "-i", filename, "-map", "0", "-c", "copy",
                "-reset_timestamps", "1", tmp_filename,
            ], check=True)
            os.replace(tmp_filename, filename)
        except Exception as e:
            self.logger.error(f"ffmpeg timestamp fix failed for {filename}: {e}")


    """Recording"""
    def _stop_recording_video(self):
        """Stop recording current segment"""
        # Close the encoder-active window before stop_encoder() so the CSV
        # flush thread stops appending rows for any frames delivered during
        # teardown (see _encoder_active).
        self._encoder_active = False
        self._encoder_stop_ns = time.time_ns()
        self._stop_main_encoder()
        self.last_video_segment = self.current_video_segment

    def _stop_main_encoder(self) -> None:
        """stop_encoder() for the recording encoder, tolerant of a stale
        handle (test D: self.main_encoder had been replaced by a mid-recording
        reconfigure while the real encoder kept running). Recording only ever
        starts one picamera2 encoder -- the MJPEG preview is encoded in Python
        -- so stopping every running encoder is the safe fallback."""
        try:
            self.picam2.stop_encoder(self.main_encoder)
        except RuntimeError as e:
            self.logger.warning(
                f"stop_encoder(main) failed ({e}) -- stopping every running encoder")
            self.picam2.stop_encoder()

    def _recording_active(self) -> bool:
        rec = getattr(self, "recording", None)
        return bool(rec is not None and getattr(rec, "is_recording", False))

    def on_recording_stopped(self) -> None:
        """Apply camera restarts deferred while recording."""
        keys, self._deferred_restart_keys = self._deferred_restart_keys, set()
        if keys:
            self.logger.info(
                f"Recording stopped -- applying deferred camera restart for {sorted(keys)}")
            try:
                self.configure_module_special(sorted(keys))
            except Exception as e:
                self.logger.error(f"Deferred camera restart failed: {e}", exc_info=True)


    def _stop_recording(self) -> bool:
        """Shared implementation of Module's abstract stop-recording hook."""
        encoder_stopped = False
        try:
            self.logger.info("Attempting to stop camera recording")

            self._stop_recording_video()  # flips _encoder_active off first
            encoder_stopped = True
            self._join_segment_finalise()
            final_segment_rows = self._frame_id  # frozen once the encoder is idle
            final_segment_dropped = self._segment_dropped

            # Provenance sidecar for the final segment — written *before* the
            # `.ts` remux below so csv_rows_written is the pre-remux truth.
            if self.current_video_segment:
                self._write_recording_json(
                    self.current_video_segment,
                    self._segment_encoder_start_ns or self._encoder_start_ns,
                    self._encoder_stop_ns, final_segment_rows,
                    final_segment_dropped,
                )

            self._close_timestamp_csv()

            # Reconciliation line: the encoder-active window vs the CSV rows
            # written for the final segment. A large mismatch between rows and
            # (window / frame interval) points at frames landing outside the
            # gate — the thing that historically desynced row i from frame i.
            if self._encoder_stop_ns > self._encoder_start_ns:
                window_s = (self._encoder_stop_ns - self._encoder_start_ns) / 1e9
                expected = window_s * self.fps if self.fps else 0
                self.logger.info(
                    f"Encoder-active window {window_s:.3f}s "
                    f"(~{expected:.0f} frames at {self.fps} fps); "
                    f"final segment wrote {final_segment_rows} CSV rows"
                )

            # The `.ts` remux resets mpegts positioning PTS but is a suspect
            # for dropping edge frames on a sync-client stream (frame count
            # then disagrees with the CSV -- see
            # plans/multicam-frame-alignment-and-sync-provenance.md). Toggle
            # off to measure with/without (A4), or if a consumer is found to
            # need it it can be made lossless instead.
            if self.config.get("recording.fix_positioning_timestamps", True):
                for file in self.session_files:
                    if file.endswith(".ts"):
                        self.logger.info(
                            f"Fixing positioning timestamps for {file}")
                        self._fix_positioning_timestamps(file)
            else:
                self.logger.info(
                    "recording.fix_positioning_timestamps=false — "
                    "skipping the .ts remux")

            self.facade.stage_file_for_export(self.current_video_segment)
            return True

        except Exception as e:
            self.logger.exception(f"Error stopping recording: {e}")
            if not encoder_stopped:
                return False
            # The encoder is stopped, so the segment is complete on disk:
            # stage it anyway rather than leave it stranded in pending/.
            try:
                self._close_timestamp_csv()
            except Exception:
                self.logger.exception("Closing the timestamp CSV after a stop error failed")
            if self.current_video_segment:
                self.facade.stage_file_for_export(self.current_video_segment)
            return True


    def _check_recording_alive(self) -> tuple[bool, str | None]:
        """Report if the capture pipeline has gone silent -- no frames
        processed recently despite an active recording. Distinct from the
        per-frame dropped_before count in the CSV sidecar (occasional missed
        frames): this catches the pipeline stalling or the encoder dying
        outright, which dropped_before can't, since it's only ever computed
        from frames that did arrive.

        Also fails on a *sustained* elevated drop rate / jittery cadence
        while frames are still flowing -- the silence check alone would pass
        a camera running at half its target fps or shedding 5% of frames to
        CPU/NPU contention. Feeds the same 2-strike _monitor_recording_health
        -> recording_health_warning path, so the operator alert is raised
        with a specific reason. Segment-rotation gaps are absorbed by that
        strike count plus the rolling window."""
        if self._last_frame_wall_time is None:
            return True, None
        silence_secs = time.time() - self._last_frame_wall_time
        max_silence_secs = self.config.get("recording._health_check_camera_silence_secs", 5.0)
        if silence_secs > max_silence_secs:
            return False, f"no frames processed in {silence_secs:.1f}s"
        level, detail, _ = self._capture_cadence_status()
        if level == "warn":
            return False, detail
        return True, None

    def _record_cadence_sample(self, delta_ms, dropped_before) -> None:
        """Append one inter-frame sample and prune the window. Called from
        _frame_precallback for every frame that has a numeric delta_ms."""
        now = time.monotonic()
        w = self._cadence_window
        dropped = int(dropped_before or 0)
        w.append((now, float(delta_ms), dropped))
        self._cadence_dropped += dropped
        window_s = self.config.get("recording._cadence_window_secs", 10.0)
        cutoff = now - window_s
        while w and w[0][0] < cutoff:
            self._cadence_dropped -= w.popleft()[2]

    def _capture_cadence_status(self) -> tuple[str, str | None, dict]:
        """Summarise the rolling capture-cadence window.

        Returns (level, detail, stats) where level is:
          "insufficient" - not enough samples yet (just started / very low fps)
          "ok"           - rate stable, drop fraction low
          "warn"         - measured fps well below target, OR estimated drop
                           fraction / inter-frame CV over threshold
        stats carries the raw numbers for logging / the health payload."""
        w = list(self._cadence_window)
        min_n = int(self.config.get("recording._cadence_min_samples", 30))
        if len(w) < min_n:
            return "insufficient", None, {}
        deltas = [d for _, d, _ in w]
        dropped = sum(dr for _, _, dr in w)
        n = len(w)
        mean = sum(deltas) / n
        if mean <= 0:
            return "insufficient", None, {}
        var = sum((x - mean) ** 2 for x in deltas) / n
        rate_cv = (var ** 0.5) / mean
        dropped_frac = dropped / (n + dropped)
        span_s = w[-1][0] - w[0][0]
        measured_fps = n / span_s if span_s > 0 else 0.0
        stats = {
            "rate_cv": round(rate_cv, 4),
            "dropped_frac": round(dropped_frac, 5),
            "measured_fps": round(measured_fps, 1),
            "target_fps": self.fps,
            "window_s": round(span_s, 1),
            "samples": n,
        }
        cv_warn = self.config.get("recording._cadence_rate_cv_warn", 0.08)
        drop_warn = self.config.get("recording._cadence_dropped_frac_warn", 0.005)
        fps_floor = self.config.get("recording._cadence_fps_floor_frac", 0.8)
        problems = []
        if self.fps and measured_fps < fps_floor * self.fps:
            problems.append(f"{measured_fps:.1f} fps vs target {self.fps}")
        if dropped_frac > drop_warn:
            problems.append(f"{dropped_frac * 100:.1f}% frames dropped")
        if rate_cv > cv_warn:
            problems.append(f"gap CV {rate_cv:.3f}")
        if problems:
            return "warn", (
                "unstable capture (" + ", ".join(problems)
                + f", {span_s:.0f}s) -- CPU/NPU load? "
                "(hailo infer_every_n / preview inference, sync client)"
            ), stats
        return "ok", f"{measured_fps:.1f} fps, gap CV {rate_cv:.3f}", stats

    def frame_clock_status(self) -> dict | None:
        """This camera's frame clock over the last ~10 s, for the heartbeat
        (ModuleHealthSnapshot.frame_clock): the fitted time of the newest
        frame, the frame period and the camera's own timing jitter, plus its
        FrameSync role. The controller places sync clients on the server's
        grid with it (controller/framesync_live.py). None when no frames have
        arrived in the last few seconds."""
        ts = list(self._frame_clock_ts)
        if not ts or time.time_ns() - ts[-1] > 3_000_000_000:
            return None
        fit = frame_clock.fit_frame_clock(
            ts, window_s=self.config.get("recording._cadence_window_secs", 10.0))
        if fit is None:
            return None
        fit["sync_mode"] = self.config.get("camera.sync_mode", "none") or "none"
        return fit


    """Timestamping frames"""
    # Cached wall-clock minus monotonic offset in nanoseconds.
    # Recomputed at most once per second; drift between recomputations is <1 µs.
    _wall_mono_offset_ns: int = 0
    _wall_mono_offset_updated_s: float = 0.0

    def _get_wall_mono_offset_ns(self) -> int:
        now = time.monotonic()
        if now - self._wall_mono_offset_updated_s >= 0.01:
            self._wall_mono_offset_ns = int((time.time() - now) * 1e9)
            self._wall_mono_offset_updated_s = now
        return self._wall_mono_offset_ns

    def _get_frame_timestamp(self, metadata: dict) -> int | None:
        """Return the frame exposure time as wall-clock nanoseconds.

        Prefers SensorTimestamp (hardware-stamped at actual sensor exposure,
        CLOCK_MONOTONIC) converted to CLOCK_REALTIME.  Falls back to
        FrameWallClock if SensorTimestamp is unavailable.
        """
        try:
            sensor_ts = metadata.get('SensorTimestamp')
            if sensor_ts is not None:
                return sensor_ts + self._get_wall_mono_offset_ns()
            frame_wall_clock = metadata.get('FrameWallClock')
            if frame_wall_clock is not None:
                return frame_wall_clock
            return None
        except Exception as e:
            self._rl_log.error("frame_ts_meta", f"Error reading frame timestamp metadata: {e}")
            return None


    def _process_main_frame(self, m: MappedArray, timing: FrameTiming) -> dict:
        """Hook: subclass-specific per-frame processing/overlays on the main stream,
        run after shared rotation/monochrome and before the timestamp overlay.

        Return a dict of extra CSV column values keyed by name (matching
        CSV_EXTRA_COLUMNS) — the shared CSV writer appends them to the base row.
        Default: no-op, no extra columns.
        """
        return {}

    def _process_lores_frame(self, m: MappedArray, timing: FrameTiming) -> None:
        """Hook: subclass-specific overlays on the (never-rotated-here) lores
        stream, run only while actively streaming and within the throttle
        interval. Default: no-op."""
        pass

    def _process_main_preview_frame(self, m: "_FrameShim", timing: FrameTiming) -> None:
        """Hook: overlays for the high-quality livestream, which is a copy of
        the recorded main frame (so it already carries whatever
        _process_main_frame burned in). Only add preview-only overlays here.
        Default: no-op."""
        pass

    def _frame_request_hook(self, req, timing: FrameTiming, main_shape: tuple,
                            main_rot_k: int) -> Any:
        """Hook: runs on EVERY frame (recording or not) after the main-stream
        processing, with the libcamera request (map other streams with
        MappedArray(req, "lores")). `main_rot_k` is the number of np.rot90
        quarter turns applied to the main frame in place (0 unless a software
        rotation was applied: 90/270 on a square output). Whatever it returns is handed to
        _emit_csv_row with this frame's row. Default: no-op."""
        return None

    def _emit_csv_row(self, row: list, token: Any) -> None:
        """Queue one CSV row for the flush worker. A subclass may hold rows
        back (keeping their order) to fill in columns computed off the
        capture thread; it must release them before _close_timestamp_csv's
        final drain. Default: append straight away."""
        self._csv_row_buffer.append(row)

    def _after_frame_hook(self, timing: FrameTiming) -> None:
        """Hook: runs once per frame after all main/lores processing and the
        CSV write. For anything that needs to happen every frame but isn't
        frame-buffer work (e.g. polling a subprocess). Default: no-op."""
        pass


    def _warning_baseline(self, frame, line: int) -> int:
        """Baseline y for top-left warning line `line` (0, 1, ...): under a
        top timestamp drawn on this frame (its cached layout from
        _apply_timestamp), so the warnings never sit on it; else from the top."""
        y0 = 22
        h, w = frame.shape[:2]
        for stream in ("lores", "main"):
            c = getattr(self, f"_ts_layout_{stream}", None)
            # cache_key = (size_preset, view_h, view_w, text_len, compensate_k, bottom)
            if (c and c[1] == h and c[2] == w and c[4] == 0 and not c[5]
                    and c[-1] is not None):
                y0 = c[-1] + c[-3] + 18      # timestamp baseline + padding + a line
                break
        return y0 + 22 * line

    def _apply_exposure_overlay(self, frame) -> None:
        """Draw a top-left 'OVEREXPOSED N%' / 'UNDEREXPOSED N%' / 'LOW
        CONTRAST' warning when exposure_check's rolling verdict says so (a
        clipped background with a well-exposed subject is fine). No-op
        otherwise."""
        try:
            verdict = self._exposure_verdict
            if verdict == "over":
                text, col = f"OVEREXPOSED {self._exposure_over_pct:.0f}%", (60, 60, 255)   # BGR red
            elif verdict == "under":
                text, col = f"UNDEREXPOSED {self._exposure_under_pct:.0f}%", (0, 200, 255)  # amber
            elif verdict == "low_contrast":
                text, col = "LOW CONTRAST", (0, 200, 255)
            else:
                return
            y = self._warning_baseline(frame, 0)
            draw_boxed_text(frame, text, (10, y), 0.55, col)
        except Exception:
            pass

    def _apply_drop_overlay(self, frame) -> None:
        """Draw a red top-left 'DROPPED N FRAMES (last Ns)' warning while
        the rolling capture-cadence window holds any dropped frames (gaps in
        the sensor timestamps, as counted in the CSV's dropped_before), on
        the line below an exposure warning. No-op when nothing was dropped,
        so it clears itself one window after the drops stop."""
        try:
            dropped = self._cadence_dropped
            if dropped <= 0:
                return
            w = self._cadence_window
            span = w[-1][0] - w[0][0] if len(w) > 1 else 0.0
            text = f"DROPPED {dropped} FRAME{'S' if dropped != 1 else ''}"
            if span >= 1:
                text += f" (last {span:.0f}s)"
            exposure_shown = (self._exposure_verdict in ("over", "under", "low_contrast")
                              and self.config.get("camera.exposure_overlay", True))
            y = self._warning_baseline(frame, 1 if exposure_shown else 0)
            draw_boxed_text(frame, text, (10, y), 0.55, (60, 60, 255))
        except Exception:
            pass

    def _maybe_sample_exposure(self, arr) -> None:
        """Once per camera.exposure_check_interval_s, assess a strided
        subsample of the frame (exposure_check.assess: clipping, spread,
        histogram) and roll the last few into _exposure_over_pct /
        _exposure_under_pct / _exposure_verdict. Logs a WARNING on the
        transition into a sustained-bad state, cleared on recovery. Cheap: a
        ~1/64 subsample once a second."""
        now = time.monotonic()
        interval = self.config.get("camera.exposure_check_interval_s", 1.0)
        if not interval or now - self._exposure_last_sample_s < interval:
            return
        self._exposure_last_sample_s = now
        try:
            hi = int(self.config.get("camera.exposure_clip_high", 250))
            lo = int(self.config.get("camera.exposure_clip_low", 5))
            warn_pct = float(self.config.get("camera.exposure_warn_pct", 5.0))
            sub = arr[::8, ::8]
            # any channel clipping counts as clipped
            luma = sub.max(axis=2) if sub.ndim == 3 else sub
            sample = exposure_check.assess(luma, hi=hi, lo=lo, warn_pct=warn_pct)
            self._exposure_latest = {**sample, "t": time.time(), "hi": hi, "lo": lo}
            self._exposure_sample_history.append(sample)
            rolled = exposure_check.verdict_of(list(self._exposure_sample_history), warn_pct)
            self._exposure_over_pct = rolled["over_pct"]
            self._exposure_under_pct = rolled["under_pct"]
            self._exposure_verdict = rolled["verdict"]

            bad = rolled["verdict"] != "ok"
            if bad and not self._exposure_warned:
                why = {
                    "over": f"{rolled['over_pct']:.1f}% of the frame is clipped white "
                            f"and nothing in it is dark -- lower exposure/gain",
                    "under": f"{rolled['under_pct']:.1f}% of the frame is crushed black "
                             f"and nothing in it is bright -- raise exposure/gain",
                    "low_contrast": f"the image uses only ~{rolled['span']:.0f} grey "
                                    f"levels -- raise contrast or exposure",
                }[rolled["verdict"]]
                self.logger.warning(f"Exposure: {why}")
            elif not bad and self._exposure_warned:
                self.logger.info("Exposure back within range")
            self._exposure_warned = bad
        except Exception as e:
            self.logger.debug(f"Exposure sample failed: {e}")

    # Per-frame cost, logged with "Recording alive": time in our two callbacks
    # and the CPU the camera thread used in all (callbacks + picamera2's own
    # work on that thread). Two perf_counter calls a frame.
    _cb_pre_s = 0.0
    _cb_post_s = 0.0
    _cb_thread_cpu0 = None

    def _timed_precallback(self, req) -> None:
        t = time.perf_counter()
        try:
            self._frame_precallback(req)
        finally:
            self._cb_pre_s += time.perf_counter() - t

    def _timed_post_callback(self, req) -> None:
        t = time.perf_counter()
        try:
            self._stream_post_callback(req)
        finally:
            self._cb_post_s += time.perf_counter() - t

    def _callback_cost_text(self, frames: int) -> str:
        """", callbacks pre 4.1 / post 0.3 ms a frame, camera thread 61 % of a
        core" over the window since the last call; resets the counters."""
        cpu = time.thread_time()
        prev, self._cb_thread_cpu0 = self._cb_thread_cpu0, cpu
        pre, post = self._cb_pre_s, self._cb_post_s
        self._cb_pre_s = self._cb_post_s = 0.0
        if not frames:
            return ""
        text = (f", callbacks pre {pre / frames * 1e3:.1f} / "
                f"post {post / frames * 1e3:.1f} ms a frame")
        elapsed = getattr(self, "_cb_window_s", 0.0)
        if prev is not None and elapsed > 0:
            text += f", camera thread {100 * (cpu - prev) / elapsed:.0f}% of a core"
        return text

    def _preview_interval_s(self) -> float:
        """Least time between encoded preview frames."""
        interval = 0.0 if self.fps <= 35 else 1.0 / self._STREAM_FPS
        if self._PREVIEW_MAX_FPS:
            interval = max(interval, 1.0 / self._PREVIEW_MAX_FPS)
        return interval

    def _isp_saturation_supported(self) -> bool:
        picam2 = getattr(self, "picam2", None)
        try:
            return picam2 is not None and "Saturation" in picam2.camera_controls
        except Exception:  # noqa: BLE001 -- no camera yet: software fallback
            return False

    def _saturation_controls(self) -> dict:
        """{"Saturation": 0.0 | 1.0} for monochrome on/off, if the ISP has it."""
        if not self._isp_saturation_supported():
            return {}
        return {"Saturation": 0.0 if self.config.get("camera.monochrome") is True else 1.0}

    def _frame_precallback(self, req) -> None:
        try:
            self._last_frame_wall_time = time.time()
            self._last_frame_mono = time.monotonic()

            # Single metadata fetch — reused for timestamp, CSV fields, and overlays.
            meta = req.get_metadata()

            timestamp = self._get_frame_timestamp(meta)
            if timestamp is None:
                self._rl_log.warning(
                    "frame_ts_missing", "No frame timestamp available from metadata")
                return
            self._rl_log.ok("frame_ts_missing", "Frame timestamp metadata recovered")

            actual_fps = None
            if self.last_frame_timestamp:
                actual_fps = round((1 / (timestamp - self.last_frame_timestamp)) * 1e9, 1)
            self.last_frame_timestamp = timestamp

            dt = datetime.datetime.fromtimestamp(timestamp / 1e9, tz=datetime.UTC)
            timestamp_utc = dt.strftime("%Y-%m-%d %H:%M:%S.%f") + "+00:00"

            if self._csv_prev_ns is not None and self.fps:
                delta_ms       = round((timestamp - self._csv_prev_ns) / 1e6, 3)
                expected_ms    = 1000.0 / self.fps
                dropped_before = max(0, round(delta_ms / expected_ms) - 1)
                self._segment_dropped += dropped_before
                self._record_cadence_sample(delta_ms, dropped_before)
            else:
                delta_ms = dropped_before = ""
            self._csv_prev_ns = timestamp
            self._frame_clock_ts.append(timestamp)

            # Use cached config values — read once per config change, not per frame
            monochrome        = self._cb_monochrome
            overlay_timestamp = self._cb_overlay_timestamp
            rotation          = self._cb_rotation
            module_name       = self._cb_module_name or self.facade.get_module_name()

            ts_label = (f"{module_name} "
                        f"{dt.strftime('%Y-%m-%d %H:%M:%S.%f')[:-3]}+00:00")

            exposure_time_us = meta.get("ExposureTime", "")
            analogue_gain    = meta.get("AnalogueGain", "")

            timing = FrameTiming(
                timestamp_ns=timestamp, timestamp_utc=timestamp_utc, ts_label=ts_label,
                actual_fps=actual_fps, delta_ms=delta_ms, dropped_before=dropped_before,
                exposure_time_us=exposure_time_us, analogue_gain=analogue_gain,
            )

            extra = {}
            with MappedArray(req, 'main') as m:
                rotated_in_place = False
                if rotation:
                    _rot_k = rotation // 90
                    if m.array.shape[0] == m.array.shape[1] or rotation == 180:
                        m.array[:] = np.rot90(m.array, _rot_k)
                        rotated_in_place = True
                if self._cb_flip_code is not None:
                    m.array[:] = cv2.flip(m.array, self._cb_flip_code)
                if monochrome:
                    self._apply_grayscale(m)
                self._maybe_sample_exposure(m.array)
                extra = self._process_main_frame(m, timing)
                if overlay_timestamp:
                    # 90°/270° rotation on a non-square resolution can't be
                    # applied to the frame content itself in place (see the
                    # comment on the guard above), so the recorded video stays
                    # in its unrotated capture orientation. The timestamp still
                    # needs to read correctly once a viewer rotates the file
                    # for playback, so it's pre-rotated by the same quarter
                    # turns and placed on the edge that becomes "top" — see
                    # _apply_timestamp's compensate_k handling.
                    skipped_rotation = rotation and not rotated_in_place
                    compensate_k = rotation // 90 if skipped_rotation else 0
                    self._apply_timestamp(
                        m.array, ts_label, "main", compensate_k=compensate_k,
                    )
                main_shape = m.array.shape

            # Per-frame hook with the whole request (e.g. hailo_camera hands
            # the lores frame of EVERY frame to its pose model). Told how many
            # quarter turns the main frame was rotated in place, so it can
            # orient other streams the same way.
            csv_token = self._frame_request_hook(
                req, timing, main_shape,
                rotation // 90 if rotated_in_place else 0,
            )

            # Buffer CSV row for off-thread write — no file I/O on the capture
            # thread. Gated on _encoder_active so row i always corresponds to
            # video frame i (frames delivered before start_encoder / after
            # stop_encoder are not in the video and must not be in the CSV).
            if self._timestamp_csv_writer is not None and self._encoder_active:
                wall_mono_offset = time.time() - time.monotonic()
                sync_lag_us      = meta.get("SyncTimer", "")
                colour_gains     = meta.get("ColourGains") or ("", "")
                row = [
                    self._frame_id, timestamp, timestamp_utc,
                    round(wall_mono_offset, 9),
                    delta_ms, dropped_before, sync_lag_us,
                    exposure_time_us, analogue_gain,
                    colour_gains[0], colour_gains[1],
                ]
                row.extend(extra.get(col, "") for col in self.CSV_EXTRA_COLUMNS)
                self._emit_csv_row(row, csv_token)
                self._frame_id += 1

            # Lores stream — only process frames that will actually be JPEG-encoded.
            # _stream_post_callback throttles encoding to _STREAM_FPS. Mirroring the
            # same time check here means cv2 work only happens on frames the
            # post_callback will actually encode. Both callbacks run on the same
            # capture thread so sharing _last_stream_encode_time is safe.
            #
            # Timestamp/framerate text is NOT stamped here: rotation for this stream
            # happens later in _stream_post_callback (out-of-place, on a make_array
            # copy — see comment there for why). Stamping before that rotation would
            # bake the text in at the wrong orientation/edge once the frame is
            # rotated, so the strings are cached and stamped after rotation instead.

            if self.is_streaming:
                now = time.monotonic()
                if now - self._last_stream_encode_time >= self._stream_interval_s:
                    self._preview_ts_str = ts_label if overlay_timestamp else None
                    self._preview_actual_fps = actual_fps
                    self._preview_timing = timing

            self._after_frame_hook(timing)
            self._rl_log.ok("frame_precallback", "Frame pre-callback recovered")
            self._maybe_log_throughput()

        except Exception as e:
            # Fires on the capture thread, once per frame (30-120 fps). A
            # persistent fault here would otherwise write an identical ERROR
            # line every frame forever — coalesce it.
            self._rl_log.error("frame_precallback", f"Error in frame pre-callback: {e}")


    def _maybe_log_throughput(self) -> None:
        """Emit one INFO line every camera_throughput_log_secs while recording:
        measured fps, frames + estimated drops this segment. Cheap — a single
        monotonic comparison per frame otherwise."""
        if self._timestamp_csv_writer is None:
            return
        interval = self._cb_throughput_log_secs
        if not interval or interval <= 0:
            return
        now = time.monotonic()
        if self._throughput_last_log_s == 0.0:
            self._throughput_last_log_s = now
            self._throughput_last_frame_id = self._frame_id
            self._cb_window_s = 0.0
            self._callback_cost_text(0)    # start the window
            return
        elapsed = now - self._throughput_last_log_s
        if elapsed < interval:
            return
        frames = self._frame_id - self._throughput_last_frame_id
        measured_fps = frames / elapsed if elapsed else 0.0
        self._cb_window_s = elapsed
        self.logger.info(
            f"Recording alive: {measured_fps:.1f} fps over last {elapsed:.0f}s "
            f"(target {self.fps}); segment {self._frame_id} frames, "
            f"~{self._segment_dropped} dropped{self._callback_cost_text(frames)}"
        )
        self._throughput_last_log_s = now
        self._throughput_last_frame_id = self._frame_id

    def _apply_grayscale(self, m: MappedArray) -> None:
        gray = cv2.cvtColor(m.array, cv2.COLOR_BGR2GRAY)
        cv2.cvtColor(gray, cv2.COLOR_GRAY2BGR, dst=m.array)  # in-place dst avoids allocation



    # Target fraction of image width the timestamp string should occupy per size preset.
    _TIMESTAMP_WIDTH_FRACTIONS = {"small": 0.50, "medium": 0.72, "large": 0.92}

    def _note_preview_encode(self, dt: float) -> None:
        """Smoothed rate the preview is actually encoded at (it is throttled
        to _STREAM_FPS above 35 fps). A gap over 2 s (streaming just started,
        or a stall) restarts the average rather than dragging it down."""
        if not 0 < dt < 2.0:
            self._preview_encode_fps = None
            return
        rate = 1.0 / dt
        prev = getattr(self, "_preview_encode_fps", None)
        self._preview_encode_fps = rate if prev is None else prev + 0.1 * (rate - prev)

    def _preview_fps_label(self) -> str | None:
        """Text for the preview's fps overlay: the camera's rate, and while
        the preview is throttled the rate it is shown at first, e.g.
        "24fps (cam 60)" -- the old label showed only the camera's rate."""
        cam_fps = getattr(self, "_preview_actual_fps", None)
        if not cam_fps:
            return None
        preview = getattr(self, "_preview_encode_fps", None)
        if self._stream_interval_s > 0 and preview:
            return f"{preview:.0f}fps (cam {cam_fps})"
        return f"{cam_fps}fps"

    def _apply_framerate(self, arr, framerate: str, stream: str = "main") -> None:
        """Apply the framerate to the image, top-right corner (top-center is
        already taken by the timestamp, and the bottom edge tends to sit
        under video-player controls). Size is fixed and independent of
        text_size config.

        Uses the array's actual (post-rotation) shape rather than the
        configured stream dimensions, so placement stays correct at 90/270°.
        """
        if not framerate.endswith(("fps", ")")):  # bare number: older callers
            framerate = f"{framerate}fps"
        height, width = arr.shape[:2]
        font = cv2.FONT_HERSHEY_SIMPLEX
        thickness = 1
        # Deliberately smaller and a different colour (cyan, vs. the
        # timestamp's green) so the two overlays read as distinct at a
        # glance rather than a single wall of green text.
        font_scale = max(0.15, height * 0.02 / 18 * 0.75)

        text_width, text_height = cv2.getTextSize(framerate, font, font_scale, thickness)[0]

        padding = max(4, int(height * 0.01))
        x = width - text_width - padding
        y = text_height + padding

        cv2.putText(
            img=arr, text=framerate, org=(x, y), fontFace=font,
            fontScale=font_scale, color=(255, 255, 0), thickness=thickness,  # BGR cyan
        )

    def _apply_timestamp(
        self, arr, timestamp: str, stream: str = "main", compensate_k: int = 0,
    ) -> None:
        """Apply the frame timestamp to the image.

        Layout is cached per (stream, size_preset) and recomputed whenever the
        text_size config changes or the actual frame dimensions differ from the cache.
        `arr` must already be in its final (post-rotation) orientation, UNLESS
        compensate_k is nonzero.

        compensate_k: number of un-applied 90° CCW quarter turns (1 or 3) —
        set when `arr` itself was NOT physically rotated (a 90°/270° rotation
        on a non-square main stream can't be done in place; see
        _frame_precallback). The text is rendered upright on a small canvas,
        pre-rotated by the inverse of that rotation, and pasted onto the edge
        of the unrotated frame that becomes "top" once a viewer later rotates
        the recorded file for playback — so it reads correctly there, even
        though the frame content itself stays unrotated.

        camera.timestamp_position ("top" | "bottom", default "top") picks
        the viewed edge; with compensate_k that's the opposite raw edge.
        """
        size_preset = self.config.get("camera.text_size", "medium")
        bottom = self.config.get("camera.timestamp_position", "top") == "bottom"
        cache_attr = f"_ts_layout_{stream}"
        cached = getattr(self, cache_attr, None)

        actual_height, actual_width = arr.shape[:2]
        # Font scale is computed against the eventual *viewed* width, which is
        # swapped from the raw frame's width when compensating for a skipped
        # 90°/270° rotation.
        view_width = actual_height if compensate_k in (1, 3) else actual_width
        view_height = actual_width if compensate_k in (1, 3) else actual_height
        text_len = len(timestamp)

        cache_key = (size_preset, view_height, view_width, text_len, compensate_k,
                     bottom)
        if cached is None or cached[:len(cache_key)] != cache_key:
            font = cv2.FONT_HERSHEY_SIMPLEX
            target_fraction = self._TIMESTAMP_WIDTH_FRACTIONS.get(size_preset, 0.72)
            thickness = 2 if size_preset == "large" else 1
            ref_width, _ = cv2.getTextSize(timestamp, font, 1.0, thickness)[0]
            font_scale = max(0.3, (target_fraction * view_width) / ref_width)
            text_width, text_height = cv2.getTextSize(timestamp, font, font_scale, thickness)[0]
            padding = max(4, int(view_height * 0.01))
            if compensate_k == 0:
                x = int((view_width - text_width) / 2)
                # putText's org is the text baseline (bottom-left).
                y = view_height - padding if bottom else text_height + padding
            else:
                x = y = None
            cached = (
                *cache_key, font_scale, thickness, text_width, text_height, padding, x, y,
            )
            setattr(self, cache_attr, cached)

        (*_, font_scale, thickness, text_width, text_height, padding, x, y) = cached

        if compensate_k == 0:
            cv2.putText(
                img=arr, text=timestamp, org=(x, y), fontFace=cv2.FONT_HERSHEY_SIMPLEX,
                fontScale=font_scale, color=(50, 255, 50), thickness=thickness,
            )
            return

        # Render upright on a tight canvas, then rotate the canvas by the
        # inverse of the frame's un-applied rotation so it lands correctly
        # oriented once the frame itself is later rotated for viewing.
        canvas_h = text_height + 2 * padding
        canvas_w = text_width + 2 * padding
        canvas = np.zeros((canvas_h, canvas_w, 3), dtype=arr.dtype)
        cv2.putText(
            img=canvas, text=timestamp, org=(padding, text_height + padding),
            fontFace=cv2.FONT_HERSHEY_SIMPLEX, fontScale=font_scale,
            color=(50, 255, 50), thickness=thickness,
        )
        patch = np.rot90(canvas, (4 - compensate_k) % 4)
        ph, pw = patch.shape[:2]

        # k=1: viewed top == this unrotated frame's right edge (bottom == left).
        # k=3: viewed top == its left edge (bottom == right).
        if (compensate_k == 1) != bottom:
            px = actual_width - pw - padding
        else:
            px = padding
        py = (actual_height - ph) // 2

        px = max(0, min(px, actual_width - pw))
        py = max(0, min(py, actual_height - ph))
        region = arr[py:py + ph, px:px + pw]
        np.maximum(region, patch, out=region)


    """Video streaming"""
    @command()
    def start_streaming(self, receiver_ip=None, port=None) -> bool:
        """Start streaming video to the specified receiver using Flask to send MJPEG"""
        try:
            if self.is_streaming:
                self.logger.warning("Already streaming")
                return False

            if self.picam2 is None:
                reason = self._hardware_fault_reason()
                self.logger.error(f"Cannot start streaming: {reason}")
                self.communication.send_status({
                    'type': 'streaming_start_failed',
                    'status': 'error',
                    'error': reason,
                })
                return False

            port = self.stream_port
            self.logger.info(f"Starting streaming from {self.network.ip}:{port}")

            if not self.picam2.started:
                self._start_picam()
                time.sleep(0.1)

            self.is_streaming = self.monitor_stream.start(port)
            if not self.is_streaming:
                return False

            self.communication.send_status({
                'type': 'streaming_started',
                'port': port,
                'status': 'success',
                'message': f'Streaming started from {self.network.ip}:{port}'
            })
            return True

        except Exception as e:
            self.logger.error(f"Error starting streaming: {e!s}")
            self.communication.send_status({
                'type': 'streaming_start_failed',
                'status': 'error',
                'error': f"Failed to start streaming: {e!s}"
            })
            return False


    def _stream_post_callback(self, request):
        """Capture and JPEG-encode one lores frame, throttled for high-fps cameras.

        The post-callback fires on every camera frame regardless of recording fps.
        For cameras running above 35 fps, frames are throttled to _STREAM_FPS to
        avoid saturating the CPU with JPEG encodes. For cameras at or below 35 fps
        every frame is passed through so the interval never accidentally skips
        frames (e.g. a 25 fps camera with a 24 fps throttle loses every other frame).
        """
        if not self.is_streaming:
            return
        try:
            now = time.monotonic()
            interval = self._stream_interval_s
            idle = bool(self._PREVIEW_IDLE_FPS) and self.monitor_stream.client_count == 0
            if idle:
                interval = max(interval, 1.0 / self._PREVIEW_IDLE_FPS)
            if now - self._last_stream_encode_time < interval:
                return
            # Idle encodes don't count towards the preview fps overlay.
            self._note_preview_encode(0.0 if idle else now - self._last_stream_encode_time)
            self._last_stream_encode_time = now

            high_quality = self.config.get("camera.livestream_quality", "normal") == "high"
            stream_name = "main" if high_quality else "lores"
            jpeg_quality = 90 if high_quality else 80
            frame = request.make_array(stream_name)
            rotation = getattr(self, "_rotation", 0)
            if rotation:
                k = rotation // 90
                # rot90 returns a non-contiguous view; putText below needs a
                # contiguous buffer, so make the copy once here.
                frame = np.ascontiguousarray(np.rot90(frame, k))
                if not getattr(self, "_rotation_logged", False):
                    self.logger.info(
                        f"Preview rotation: {rotation}° applied — "
                        f"output {frame.shape[1]}×{frame.shape[0]}"
                    )
                    self._rotation_logged = True
            else:
                self._rotation_logged = False

            # Timestamp/framerate for the lores stream are stamped here, after
            # rotation, so they land on the correctly-oriented final frame (see
            # comment in _frame_precallback). The "main"/high-quality path is
            # already stamped pre-rotation upstream, so skip it here.
            if stream_name == "lores":
                # Monochrome — on the copy, no DMA involved
                if self._cb_monochrome:
                    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
                    cv2.cvtColor(gray, cv2.COLOR_GRAY2BGR, dst=frame)

                # Subclass overlays (arena polygon, centroid, etc.) via shim
                timing = getattr(self, "_preview_timing", None)
                if timing is not None:
                    shim = _FrameShim(frame)
                    self._process_lores_frame(shim, timing)
                    # shim.array is the same ndarray — cv2 draws in-place, no rebind needed

                # Timestamp — already here, now just comes last
                ts_str = getattr(self, "_preview_ts_str", None)
                if ts_str:
                    self._apply_timestamp(frame, ts_str, "lores")
                if self.config.get("camera.overlay_framerate_on_preview", False):
                    label = self._preview_fps_label()
                    if label:
                        self._apply_framerate(frame, label, "lores")
            else:
                timing = getattr(self, "_preview_timing", None)
                if timing is not None:
                    self._process_main_preview_frame(_FrameShim(frame), timing)

            # Warnings top-left, under the top-centre timestamp (fps top-right,
            # subclass overlays bottom-left). Shown on either stream.
            if self.config.get("camera.exposure_overlay", True):
                self._apply_exposure_overlay(frame)
            # Dropped-frames warning, under the exposure one; nothing at rest.
            if self.config.get("camera.drop_overlay", True):
                self._apply_drop_overlay(frame)

            ret, jpeg = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, jpeg_quality])
            if not ret:
                return
            self.monitor_stream.push_frame(jpeg.tobytes())

        except Exception as e:
            self.logger.error(f"Capture error: {e}")


    def register_routes(self):
        """Register any extra Flask routes beyond the base '/', '/video_feed'
        and '/snapshot.jpg', which MJPEGStreamServer already provides.
        Subclasses (e.g. loom's /roi endpoints) should call
        super().register_routes() and add their own routes on
        self.monitor_stream.app.

        Note '/snapshot.jpg' — the still frame the crop editor and the
        frontend livestream screenshot button both fetch — now lives on
        MJPEGStreamServer itself, so every module type that serves a
        monitoring stream gets it, not just cameras."""
        @self.monitor_stream.app.route('/exposure.json')
        def exposure_json():
            """The latest exposure sample (histogram, clipping, verdict) for
            the camera card's histogram. CORS-open like /snapshot.jpg."""
            from flask import jsonify
            latest = self._exposure_latest
            body = jsonify({**(latest or {}), "verdict": self._exposure_verdict,
                            "available": latest is not None})
            body.headers["Access-Control-Allow-Origin"] = "*"
            body.headers["Cache-Control"] = "no-store"
            return body

        @self.monitor_stream.app.route('/shutdown')
        def shutdown():
            func = request.environ.get('werkzeug.server.shutdown')
            if func is None:
                raise RuntimeError('Not running with the Werkzeug Server')
            func()
            return 'Server shutting down...'

    @command()
    def stop_streaming(self) -> bool:
        """Stop streaming video"""
        try:
            if not self.is_streaming:
                self.logger.warning("Not currently streaming")
                return False

            self.monitor_stream.stop()
            self.is_streaming = False

            self.communication.send_status({
                "type": "streaming_stopped",
                "status": "success",
                "message": "Streaming stopped successfully"
            })
            return True

        except Exception as e:
            self.logger.error(f"Error stopping stream: {e}")
            self.communication.send_status({
                "type": "streaming_stopped",
                "status": "error",
                "error": f"Failed to stop streaming: {e!s}"
            })
            return False


    def start(self) -> bool:
        """Start the camera module - including streaming"""
        try:
            if not super().start():
                return False
            # TODO: add check for config parameter stream_on_start?
            self.start_streaming()
            return True
        except Exception as e:
            self.logger.error(f"Error starting module: {e}")
            return False

    def stop(self) -> bool:
        """Stop the module and cleanup"""
        try:
            if self.is_streaming:
                self.stop_streaming()
            return super().stop()
        except Exception as e:
            self.logger.error(f"Error stopping module: {e}")
            return False
