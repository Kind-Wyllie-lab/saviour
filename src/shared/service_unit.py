"""Which systemd unit this process runs under, and which camera it drives.

A Pi normally runs one module process, ``saviour.service``. A ``dual_camera``
Pi runs two (plans/dual-camera-module.md): camera 0 under ``saviour.service``
and camera 1 under ``saviour-cam1.service``, which is ``PartOf=`` the first, so
every existing ``systemctl restart saviour.service`` (update, mend, the
controller's restart) still restarts the whole Pi. saviour-config writes both
units and sets these variables in the second.
"""

from __future__ import annotations

import os

PRIMARY_UNIT = "saviour.service"
SERVICE_UNIT_ENV = "SAVIOUR_SERVICE_UNIT"
CAMERA_INDEX_ENV = "SAVIOUR_CAMERA_INDEX"


def service_unit() -> str:
    """This process's own unit: for its journal and for restarting just it."""
    return os.environ.get(SERVICE_UNIT_ENV) or PRIMARY_UNIT


def camera_index() -> int:
    """The camera connector this process drives (0 unless told otherwise)."""
    try:
        return max(0, int(os.environ.get(CAMERA_INDEX_ENV, "0")))
    except ValueError:
        return 0
