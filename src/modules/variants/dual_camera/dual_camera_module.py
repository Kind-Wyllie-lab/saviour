#!/usr/bin/env python3
"""
SAVIOUR System - Dual Camera Module (plans/dual-camera-module.md)

Two cameras on one Pi 5, one module process per camera connector: camera 0
runs under saviour.service, camera 1 under saviour-cam1.service (written by
saviour-config, PartOf saviour.service), each told its connector by
SAVIOUR_CAMERA_INDEX. Each process registers as its own module
(``dual_camera_<mac4>c0`` / ``c1``), so sessions, framesync, compose, NWB and
the camera card treat it as an ordinary camera; a wedged camera only takes
its own process down.

What the type adds over the plain camera is the per-camera load caps (bench,
2026-12-10, two IMX708s on a Pi 5 with fan): both cameras at 2304x1296@30,
1920x1080@30 and 1536x864@60 recorded clean, 2304x1296 at 40 or 50 fps only
reached ~32 fps each, while one camera alone held 2304x1296@50. The caps sit
in dual_camera_config.json (``camera._max_pixel_rate``, ``camera._max_fps``)
so the camera card reads the same numbers.
"""

import os
import sys
import time

sys.path.append(os.path.dirname(os.path.dirname(os.path.dirname(__file__))))
from modules.camera_base import CameraBase
from modules.camera_limits import capped_fps, limit_problem


class DualCameraModule(CameraBase):
    CONFIG_FILENAME = "dual_camera_config.json"
    MULTI_INSTANCE = True
    # Two cameras at the cap leave ~35 % of the CPU; a watched preview at
    # 30 fps (JPEG + overlays, ~4 ms a frame each) took the rest and dropped
    # recorded frames (rig 2026-12-11). 15 fps halves that.
    _PREVIEW_MAX_FPS = 15.0

    # Defaults if the config lacks the keys: 2304x1296@30 per camera, and the
    # highest frame rate tested clean with both cameras running.
    MAX_PIXEL_RATE = 2304 * 1296 * 30
    MAX_FPS = 60

    def __init__(self, module_type="dual_camera"):
        super().__init__(module_type)

    def _limits(self) -> tuple[float, float]:
        return (self.config.get("camera._max_pixel_rate", self.MAX_PIXEL_RATE),
                self.config.get("camera._max_fps", self.MAX_FPS))

    def _apply_camera_limits(self) -> None:
        """Clamp at configure time too, for a config that predates the caps or
        was edited on disk."""
        max_rate, max_fps = self._limits()
        fps = capped_fps(self.width, self.height, self.fps, max_rate, max_fps)
        if fps < self.fps:
            self.logger.warning(
                f"{self.width}x{self.height} at {self.fps} fps is over the "
                f"dual-camera limit; running at {fps:g} fps.")
            self.fps = fps

    def set_config(self, config: dict, persist: bool = True):
        """A frame rate over the caps is clamped to them (not refused), and
        the controller is told the value used so it doesn't read as a failed
        sync."""
        cam = config.get("camera") if isinstance(config, dict) else None
        clamped = None
        if isinstance(cam, dict) and {"width", "height", "fps"} & cam.keys():
            width = cam.get("width", self.config.get("camera.width"))
            height = cam.get("height", self.config.get("camera.height"))
            fps = cam.get("fps", self.config.get("camera.fps"))
            if limit_problem(width, height, fps, *self._limits()):
                clamped = capped_fps(width, height, float(fps), *self._limits())
                clamped = int(clamped) if float(clamped).is_integer() else clamped
                self.logger.warning(
                    f"{width}x{height} at {fps} fps is over the dual-camera limit; "
                    f"clamped to {clamped} fps")
                config = {**config, "camera": {**cam, "fps": clamped}}
        result = super().set_config(config, persist=persist)
        if clamped is not None:
            try:
                self.communication.send_status({"type": "module_config_updated",
                                                "config": self.config.get_all()})
            except Exception as e:  # noqa: BLE001 -- the next get_config carries it
                self.logger.debug(f"Clamped fps not reported yet: {e}")
        return result

def main():
    camera = DualCameraModule()
    camera.start()

    # Keep running until interrupted
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        print("\nShutting down...")
        camera.stop()


if __name__ == '__main__':
    main()
