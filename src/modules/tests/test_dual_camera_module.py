"""dual_camera (plans/dual-camera-module.md): per-camera caps, and the
multi-instance plumbing in Module (IDs, paths, Pi-wide jobs on camera 0 only).

Built with __new__ like test_camera_base.py: no camera, no network.
"""

from unittest.mock import MagicMock

import pytest

from src.modules.camera_limits import capped_fps, limit_problem, max_fps_for
from src.modules.variants.dual_camera.dual_camera_module import DualCameraModule
from src.shared import service_unit

RATE = 2304 * 1296 * 30
# The Module class DualCameraModule really inherits from (camera variants
# import camera_base as "modules.camera_base", a second copy of the package).
_MODULE_BASE = next(c for c in DualCameraModule.__mro__ if c.__name__ == "Module")


class _Cfg:
    """Just enough of Config: get(dotted key) over a nested dict."""

    def __init__(self, data=None):
        self.config = data or {}

    def get(self, key, default=None):
        cur = self.config
        for part in key.split("."):
            if not isinstance(cur, dict) or part not in cur:
                return default
            cur = cur[part]
        return cur

    def get_all(self):
        return self.config


def _dual(index=1, camera=None):
    m = DualCameraModule.__new__(DualCameraModule)
    m.logger = MagicMock()
    m.module_type = "dual_camera"
    m.instance_index = index
    m.config = _Cfg({"camera": {"width": 1920, "height": 1080, "fps": 30,
                                "_max_pixel_rate": RATE, "_max_fps": 60,
                                **(camera or {})}})
    return m


# ── camera_limits ───────────────────────────────────────────────────────────

class TestLimits:
    @pytest.mark.parametrize("w,h,fps", [
        (2304, 1296, 30), (1920, 1080, 30), (1536, 864, 60), (1280, 720, 60),
    ])
    def test_bench_clean_points_fit(self, w, h, fps):
        assert limit_problem(w, h, fps, RATE, 60) is None

    @pytest.mark.parametrize("w,h,fps", [
        (2304, 1296, 40), (2304, 1296, 50), (1920, 1080, 60),
    ])
    def test_bench_failing_points_are_over(self, w, h, fps):
        assert "most is" in limit_problem(w, h, fps, RATE, 60)

    def test_fps_cap_alone(self):
        assert "60 fps" in limit_problem(640, 480, 90, RATE, 60)

    def test_max_fps_for_size(self):
        assert max_fps_for(2304, 1296, RATE, 60) == 30
        assert max_fps_for(1920, 1080, RATE, 60) == 43
        assert max_fps_for(640, 480, RATE, 60) == 60

    def test_capped_fps(self):
        assert capped_fps(2304, 1296, 50, RATE, 60) == 30
        assert capped_fps(1920, 1080, 25, RATE, 60) == 25

    def test_missing_values_mean_no_limit(self):
        assert limit_problem(None, 1080, 30, RATE, 60) is None
        assert limit_problem(1920, 1080, 500, None, None) is None


# ── DualCameraModule ────────────────────────────────────────────────────────

class TestDualCameraModule:
    def test_clamps_config_over_cap(self, monkeypatch):
        parent = MagicMock(return_value={"result": "success"})
        monkeypatch.setattr(_MODULE_BASE, "set_config", parent)
        m = _dual()
        m.communication = MagicMock()
        assert m.set_config({"camera": {"fps": 60}}) == {"result": "success"}
        sent = parent.call_args.args[0]
        assert sent["camera"]["fps"] == 43          # 2304x1296x30 / 1920x1080
        m.communication.send_status.assert_called_once()
        assert m.communication.send_status.call_args.args[0]["type"] == "module_config_updated"

    def test_passes_config_within_cap(self, monkeypatch):
        parent = MagicMock(return_value={"result": "success"})
        monkeypatch.setattr(_MODULE_BASE, "set_config", parent)
        m = _dual()
        assert m.set_config({"camera": {"width": 2304, "height": 1296}}) == {"result": "success"}
        parent.assert_called_once()

    def test_non_camera_config_untouched(self, monkeypatch):
        parent = MagicMock(return_value={"result": "success"})
        monkeypatch.setattr(_MODULE_BASE, "set_config", parent)
        _dual(camera={"fps": 90}).set_config({"module": {"name": "x"}})
        parent.assert_called_once()

    def test_configure_time_clamp(self):
        m = _dual()
        m.width, m.height, m.fps = 2304, 1296, 50
        m._apply_camera_limits()
        assert m.fps == 30
        m.logger.warning.assert_called_once()

    def test_camera_index_and_stream_port(self):
        assert _dual(0).camera_index == 0 and _dual(0).stream_port == 8080
        assert _dual(1).camera_index == 1 and _dual(1).stream_port == 8081


# ── Module multi-instance plumbing ──────────────────────────────────────────

class TestInstances:
    def test_module_id_suffix(self, monkeypatch):
        m = _dual(1)
        monkeypatch.setattr(m, "get_mac_address", lambda iface="eth0": "2ccf67591a3f")
        assert m.generate_module_id("dual_camera") == "dual_camera_1a3fc1"
        # A retype to another type gets a plain ID.
        assert m.generate_module_id("camera") == "camera_1a3f"

    def test_ordinary_module_id_unchanged(self, monkeypatch):
        m = _dual(None)
        monkeypatch.setattr(m, "get_mac_address", lambda iface="eth0": "2ccf67591a3f")
        assert m.generate_module_id("dual_camera") == "dual_camera_1a3f"

    def test_id_keeps_controller_type_and_export_short_id(self):
        from src.controller.modules import _type_from_id
        assert _type_from_id("dual_camera_1a3fc1") == "dual_camera"
        assert "dual_camera_1a3fc1".split("-")[-1].split("_")[-1] == "1a3fc1"

    def test_primary_flags(self):
        assert _dual(None).is_primary_instance
        assert _dual(0).is_primary_instance
        assert not _dual(1).is_primary_instance

    def test_paths_for_camera_1(self):
        m = _dual(1)
        m.config = _Cfg({"recording": {"_recording_folder": "/var/lib/saviour/recordings"}})
        assert m._instance_active_config_path() == "/etc/saviour/module/c1/active_config.json"
        m._apply_instance_paths()
        assert m.config.get("recording.recording_folder") == "/var/lib/saviour/recordings_c1"
        assert m.config.get("recording._recording_folder") == "/var/lib/saviour/recordings_c1"

    def test_camera_0_keeps_default_paths(self):
        m = _dual(0)
        m.config = _Cfg({"recording": {"_recording_folder": "/var/lib/saviour/recordings"}})
        assert m._instance_active_config_path() is None
        m._apply_instance_paths()
        assert m.config.get("recording.recording_folder") is None

    def test_hand_set_folder_kept(self):
        m = _dual(1)
        m.config = _Cfg({"recording": {"recording_folder": "/data/cam1",
                                       "_recording_folder": "/data/cam1"}})
        m._apply_instance_paths()
        assert m.config.get("recording.recording_folder") == "/data/cam1"

    def test_restart_ptp_only_on_camera_0(self):
        m = _dual(1)
        m.ptp = MagicMock()
        assert m._restart_ptp()["status"] == "skipped"
        m.ptp.restart.assert_not_called()
        m0 = _dual(0)
        m0.ptp = MagicMock()
        m0._restart_ptp()
        m0.ptp.restart.assert_called_once()


class TestServiceUnit:
    def test_defaults(self, monkeypatch):
        monkeypatch.delenv(service_unit.SERVICE_UNIT_ENV, raising=False)
        monkeypatch.delenv(service_unit.CAMERA_INDEX_ENV, raising=False)
        assert service_unit.service_unit() == "saviour.service"
        assert service_unit.camera_index() == 0

    def test_from_environment(self, monkeypatch):
        monkeypatch.setenv(service_unit.SERVICE_UNIT_ENV, "saviour-cam1.service")
        monkeypatch.setenv(service_unit.CAMERA_INDEX_ENV, "1")
        assert service_unit.service_unit() == "saviour-cam1.service"
        assert service_unit.camera_index() == 1

    def test_bad_index(self, monkeypatch):
        monkeypatch.setenv(service_unit.CAMERA_INDEX_ENV, "x")
        assert service_unit.camera_index() == 0
