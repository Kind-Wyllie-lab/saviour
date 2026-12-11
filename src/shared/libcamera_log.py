"""libcamera log levels from a camera module's config, for field debugging.

libcamera reads ``LIBCAMERA_LOG_LEVELS`` once, when the library loads (on
``import picamera2``), long before the module's Config object exists. So this
reads ``camera.libcamera_log_levels`` straight from this camera's active
config file and sets the variable, and camera_base calls it before importing
picamera2. Example value: ``RPiSync:DEBUG`` (every frame-sync correction).
Takes effect at the next service start; an environment variable already set
wins. Not in any default config: PATCH it in, and it goes again at the next
full config save from the web UI, which is what a debugging switch wants.
"""
from __future__ import annotations

import json
import os
import re

from src.shared.service_unit import camera_index

ENV = "LIBCAMERA_LOG_LEVELS"
_VALID = re.compile(r"^[\w*.]+:\w+(,[\w*.]+:\w+)*$")


def active_config_path(index: int) -> str:
    """Where camera ``index``'s active config lives (module._instance_active_config_path)."""
    if index <= 0:
        return "/etc/saviour/module/active_config.json"
    return f"/etc/saviour/module/c{index}/active_config.json"


def apply_log_levels(path: str | None = None) -> str | None:
    """Set LIBCAMERA_LOG_LEVELS from the config; returns the value set, if any."""
    if os.environ.get(ENV):
        return None
    try:
        with open(path or active_config_path(camera_index())) as f:
            value = (json.load(f).get("camera") or {}).get("libcamera_log_levels")
    except (OSError, ValueError, AttributeError):
        return None
    if not isinstance(value, str) or not _VALID.match(value.strip()):
        return None
    os.environ[ENV] = value.strip()
    return os.environ[ENV]
