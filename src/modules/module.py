#!/usr/bin/env python3
"""
SAVIOUR System - Base Module Class

This is the base class for all peripheral modules in the Habitat system.

Author: Andrew SG
Created: 17/03/2025
"""

import os
import sys

from dotenv import load_dotenv

load_dotenv()
sys.path.append(os.path.dirname(os.path.dirname(os.path.dirname(__file__))))
import datetime
import json
import logging
import subprocess
import tempfile
import threading
import time
from abc import ABC, abstractmethod
from typing import Any

INSTALL_DIR = "/usr/local/src/saviour"
# Updates are downloaded and unpacked here (disk-backed; /tmp is RAM).
UPDATE_WORK_PARENT = "/var/tmp"
UPDATE_WORK_PREFIX = "saviour_update_"
# A work dir older than this is a leftover, not an update in progress (one
# takes about a minute; a sibling process on a dual_camera Pi may be mid-way).
UPDATE_WORK_STALE_S = 600


def clean_stale_update_dirs(parent: str = UPDATE_WORK_PARENT,
                            stale_s: float = UPDATE_WORK_STALE_S,
                            now: float | None = None) -> list[str]:
    """Remove update work dirs (`saviour_update_*`) older than `stale_s`.

    Each update used to leave one (~250 MB): the restart it triggers killed
    the process while its `finally` was still deleting the dir. Twenty
    deploys filled a sound module's 15 GB card (2026-12-16). Returns the
    paths removed."""
    import shutil
    now = time.time() if now is None else now
    removed = []
    try:
        names = os.listdir(parent)
    except OSError:
        return removed
    for name in names:
        if not name.startswith(UPDATE_WORK_PREFIX):
            continue
        path = os.path.join(parent, name)
        try:
            if not os.path.isdir(path) or os.path.islink(path):
                continue
            if now - os.path.getmtime(path) < stale_s:
                continue
        except OSError:
            continue
        shutil.rmtree(path, ignore_errors=True)
        if not os.path.exists(path):
            removed.append(path)
    return removed

# mend.sh exit code meaning "mend ran fine, but a bootloader/kernel setting
# (NVMe APST / PSU_MAX_CURRENT) needs a reboot to take effect".
MEND_REBOOT_REQUIRED_EXIT = 10
# Transient unit name for a detached run_mend (see Module.run_mend).
MEND_UNIT = "saviour-mend"
# Held by whichever process is applying an update, so the second module
# process on a dual_camera Pi doesn't rsync over the same checkout at once.
UPDATE_LOCK_FILE = "/run/saviour-update.lock"
DEFAULT_RECORDING_FOLDER = "/var/lib/saviour/recordings"
DEFAULT_EXPORT_MOUNT = "/mnt/export"
RETYPE_UNIT = "saviour-retype"
SAVIOUR_CONFIG = "/usr/local/bin/saviour-config"

# Check if running under systemd
is_systemd = os.environ.get('INVOCATION_ID') is not None

# Setup logging ONCE for all modules
if is_systemd:
    # Under systemd, let it handle timestamps
    format_string = '%(levelname)s - %(name)s - %(message)s'
else:
    # When running directly, include timestamps
    format_string = '%(asctime)s - %(levelname)s - %(name)s - %(message)s'

# Setup logging ONCE for all additional classes that log.
# Use the systemd-aware format_string computed above: bare (systemd adds its
# own timestamp) under the service, timestamped when run directly.
logging.basicConfig(
    level=logging.INFO,
    format=format_string
)

# Import managers
from src.modules.command import Command
from src.modules.communication import Communication
from src.modules.config import Config
from src.modules.config import sanitise_config as _sanitise_config
from src.modules.export import Export
from src.modules.facade import ModuleFacade
from src.modules.health import Health
from src.modules.network import Network
from src.modules.ptp import PTP, PTPRole
from src.modules.recording import Recording
from src.modules.status_led import BLINK, OFF, ON, StatusLed
from src.shared import build_id, sd_watchdog, timestamps
from src.shared.dep_check import missing_dependencies
from src.shared.service_unit import PRIMARY_UNIT, camera_index, service_unit
from src.shared.zip_extract import extract_preserving_permissions


def command(name=None):
    """
    Decorator to mark a method as a command.
    Can be used as @command() or @command(name="foo")
    Commands should return a dict response.

    """
    def decorator(func):
        func._is_command = True
        func._cmd_name = name or func.__name__
        return func
    return decorator


def check(name=None):
    """
    Decorator to mark a method as a ready check.
    Can be used as @command() or @command(name="foo")
    Commands should return a tuple response: bool for whether succeeded, str message describing the result.
    """
    def decorator(func):
        func._is_check = True
        func._cmd_name = name or func.__name__
        return func
    return decorator


CONTROLLER_IP_FILE = "/var/lib/saviour/controller_ip"
# Waits before each on-connect SSH settings sync attempt (_sync_ssh_access_soon).
SSH_SYNC_DELAYS_S = (3, 15, 60)


def _remember_controller_ip(ip: str, logger=None) -> None:
    """Record the controller's address for `saviour-config --apply-ssh`, which
    fetches the SSH CA from it (a shell script can't do the mDNS lookup the
    service does). Best-effort: a failure only means mend falls back to
    10.0.0.1."""
    try:
        os.makedirs(os.path.dirname(CONTROLLER_IP_FILE), exist_ok=True)
        tmp = CONTROLLER_IP_FILE + ".tmp"
        with open(tmp, "w") as f:
            f.write(f"{ip}\n")
        os.replace(tmp, CONTROLLER_IP_FILE)
    except OSError as e:
        if logger:
            logger.debug(f"could not record controller IP: {e}")


class Module(ABC):
    """
    Base class for all modules in the Habitat Controller.

    This class provides common functionality that all hardware modules (camera, microphone, TTL IO, RFID) share.
    It handles network communication with the main controller, PTP synchronization, power management, health monitoring, and basic lifecycle operations.

    Attributes:
        module_id (str): Unique identifier for the module
        module_type (str): Type of module (camera, microphone, ttl_io, rfid)
        config (dict): Configuration parameters for the module

    """
    # Names of the built-in checks in `self.checks` — excluded from the
    # auto-discovered `module_checks` list since they're already run unconditionally.
    _BASE_CHECK_NAMES = {
        "_check_running", "_check_readwrite", "_check_diskspace",
        "_check_ptp", "_check_recording", "_check_export",
    }

    # A heartbeat loop that hasn't iterated for this long, or a command that
    # has held the listener this long, withholds the systemd watchdog
    # keep-alive so the service restarts (src/shared/sd_watchdog.py).
    _WATCHDOG_HEARTBEAT_STALL_S = 60
    _WATCHDOG_COMMAND_STALL_S = 300

    # A type that runs one module process per camera on one Pi (dual_camera,
    # plans/dual-camera-module.md). Each process reads its camera index from
    # the environment (src/shared/service_unit.py) and gets its own module
    # ID, active config, recording folder and export mount; only index 0
    # does the Pi-wide jobs (PTP restarts, SSH settings).
    MULTI_INSTANCE = False

    def __init__(self, module_type: str):
        # Setup logging first
        self.logger = logging.getLogger(__name__)
        # systemd watchdog before anything slow (network waits, camera init):
        # a frozen interpreter then gets restarted instead of sitting silent.
        sd_watchdog.start(self._watchdog_alive, logger=self.logger)

        # Module type
        self.module_type = module_type
        # Camera index on a multi-instance Pi; None for every other type.
        self.instance_index: int | None = camera_index() if self.MULTI_INSTANCE else None
        self.module_id = self.generate_module_id(self.module_type)
        self.description = "No description" # A human readable description to be overridden by child classes
        self.version = self._get_version()
        # Which package build is installed (plans/module-version-sync.md);
        # an update restarts the process, so read once.
        self.build = build_id.read_installed(INSTALL_DIR)
        try:
            self._missing_packages = missing_dependencies(INSTALL_DIR)
        except Exception:  # noqa: BLE001 -- a broken pyproject mustn't stop the module
            self._missing_packages = []


        self.logger.info(f"Initializing {self.module_type} module {self.module_id}, SAVIOUR {self.version}")

        # Manager objects
        active_path = self._instance_active_config_path()
        self.config = Config(active_config_path=active_path) if active_path else Config()
        self._apply_instance_paths()

        # Ensure group is set — active_config.json created before this field
        # existed (or saved with an empty value) would otherwise override the
        # base-config default and leave the module unsubscribed from its group topic.
        if not self.config.get("module.group"):
            self.logger.info(
                f"module.group not set, defaulting to module type '{self.module_type}'"
            )
            self.config.set("module.group", self.module_type)

        self.export = Export(module_id=self.module_id, config=self.config,
                             shape_traffic=self.is_primary_instance)  # Samba share export
        if not self.is_primary_instance:
            # Its own mount: the readiness check mounts the share and unmounts
            # it after, which would pull it from under camera 0's export.
            self.export.mount_point = f"{DEFAULT_EXPORT_MOUNT}_c{self.instance_index}"
        self.communication = Communication(config=self.config) # Communication object - handles ZMQ messaging
        self.health = Health(config=self.config) # Health object - monitors system health e.g. temperature, resource utilisation, ptp sync
        self.ptp = PTP(role=PTPRole.SLAVE) # PTP object - initialises ptp sync
        self.recording = Recording(config=self.config) # Recording object - sets up, maintains and manages recording sessions
        self.command = Command(config=self.config) # Command object - routes incoming commands
        self.network = Network(self.config, module_id=self.module_id, module_type=self.module_type) # Network object - registers zeroconf service, discovers controller
        self.facade = ModuleFacade(module=self) # API object - provides internal routing between objects e.g. network and recording
        # Export progress for the controller's session page (files / bytes).
        self.export.on_progress = lambda p: self.facade.send_status(
            {"type": "export_progress", **p})
        self.export.on_integrity_fault = lambda f: self.facade.send_status(
            {"type": "export_integrity_fault", **f})
        # Front-panel light (module.status_led_pin): on while recording,
        # blinking on a hardware fault.
        self.status_led = StatusLed(self.config.get, self._status_led_state,
                                    logger=self.logger)

        # A registry of commands that the module can respond to
        self.command_callbacks = {
            'restart_ptp': self._restart_ptp, # Restart PTP services
            'get_health': self.health.get_health,
            'start_recording': self.recording.start_recording,
            'stop_recording': self.recording.stop_recording,
            'list_recordings': self.list_recordings,
            'list_commands': self.list_commands,
            'get_config': self.get_config, # Gets the complete config from
            'set_config': self._handle_set_config,
            # 'set_config': lambda config: self.set_config(config, persist=True), # Uses a dict to update the config manager
            'validate_readiness': self.validate_readiness, # Validate module readiness for recording
            'shutdown': self._shutdown,
            "update_saviour": self.update_saviour,
            "reboot": self.reboot,
            "restart_service": self.restart_service,
            "run_mend": self.run_mend,
            "apply_ssh_access": self.apply_ssh_access,
            "reset_config": self.reset_config,
            "start_export": self.start_export,
            "set_export_config": self.set_export_config,
            "get_diagnostics": self.get_diagnostics,
        }

        # Register callbacks and facade
        self.config.configure_module = self.configure_module
        self.network.facade = self.facade
        self.health.facade = self.facade
        self.communication.facade = self.facade
        self.command.facade = self.facade
        self.export.facade = self.facade
        self.recording.facade = self.facade

        # Register commands with command router
        self.command.set_commands(self.command_callbacks)

        # Recording management
        self.recording_session_id = None
        self.current_filename_prefix = None
        self.session_files = []

        # Control State flags
        self.is_running = False  # Start as False
        self.is_recording = False # Flag to indicate if the module is recording e.g. video, TTL, audio, etc.
        self.is_streaming = False # Flag to indicate if the module is streaming on a network port e.g. video, TTL, audio, etc.
        self.is_connected_to_controller = False
        self.is_ready = False  # Flag to indicate if module is ready for recording
        self.last_readiness_check = None  # Timestamp of last readiness check

        # Prevents concurrent mDNS events from running when_controller_discovered
        # simultaneously, which would interleave ZMQ cleanup and reconnect.
        self._discovery_lock = threading.Lock()

        # Ready checks
        self.checks = [
            self._check_running,
            self._check_readwrite,
            self._check_diskspace,
            self._check_ptp,
            self._check_recording,
            self._check_export,
        ]

        # Auto-discover any @command()/@check()-decorated methods anywhere in this
        # class's MRO — a module author only needs to decorate a method, no manual
        # dict/list registration required. module_checks may still be overridden by
        # a subclass assigning `self.module_checks = [...]` after `super().__init__()`.
        self._finalize_command_registration()

        self.logger.info(f"Registered these readiness checks: {self.checks}")

        # Track when module started for uptime calculation
        self.start_time = None

        # Log to file if enabled
        if self.config.get("logging.to_file", True):
            self.setup_logger_file_handling()


        # self.check_interrupted_recordings()


    def _auto_register_decorated_methods(self) -> tuple[dict[str, Any], list]:
        """Scan this instance's full class hierarchy for @command()/@check()
        methods and return (commands, module_checks) ready to register.

        `dir(type(self))` walks the MRO de-duplicated, with the most-derived
        override winning, so this picks up decorated methods defined anywhere
        from `Module` down through the concrete module class — even though this
        runs during `Module.__init__`, before the subclass's own `__init__` body
        has executed (methods are class attributes, so they already exist).
        """
        commands: dict[str, Any] = {}
        module_checks = []
        for name in dir(type(self)):
            member = getattr(type(self), name, None)
            if not callable(member):
                continue
            if getattr(member, "_is_command", False):
                cmd_name = getattr(member, "_cmd_name", name)
                commands[cmd_name] = getattr(self, name)
            elif getattr(member, "_is_check", False) and name not in self._BASE_CHECK_NAMES:
                module_checks.append(getattr(self, name))
        return commands, module_checks


    def _finalize_command_registration(self) -> None:
        """Merge auto-discovered @command() methods into the command router.

        A manually-registered name always wins on collision — e.g. 'set_config'
        is deliberately wired to the kwargs-wrapping _handle_set_config, not the
        same-named @command()-decorated set_config() it wraps internally.
        Auto-discovery must not clobber that, so already-registered names are
        skipped rather than overwritten.
        """
        auto_commands, self.module_checks = self._auto_register_decorated_methods()
        auto_commands = {
            name: fn for name, fn in auto_commands.items()
            if name not in self.command.commands
        }
        self.command.set_commands(auto_commands)


    def get_module_name(self) -> str:
        name = self.config.get("module.name")
        if name == "":
            name = self.module_id
        return name


    def get_module_group(self) -> str:
        return self.config.get("module.group")


    # ── Several module processes on one Pi (MULTI_INSTANCE) ──────────────────

    @property
    def is_primary_instance(self) -> bool:
        """True for every ordinary module and for camera 0 of a dual_camera
        Pi: the process that does the Pi-wide jobs."""
        return not getattr(self, "instance_index", None)

    def _instance_active_config_path(self) -> str | None:
        """Camera 1+ keeps its config beside camera 0's, in c<N>/; camera 0
        keeps the usual path, which saviour-config and mend also read."""
        if self.is_primary_instance:
            return None
        return f"/etc/saviour/module/c{self.instance_index}/active_config.json"

    def _apply_instance_paths(self) -> None:
        """Camera 1+ records under its own folder, unless one was set by hand.
        Written straight into the config dict: ``_recording_folder`` is a
        private key, which Config.set() refuses."""
        if self.is_primary_instance:
            return
        folder = f"{DEFAULT_RECORDING_FOLDER}_c{self.instance_index}"
        rec = self.config.config.setdefault("recording", {})
        for key in ("recording_folder", "_recording_folder"):
            if rec.get(key) in (None, "", DEFAULT_RECORDING_FOLDER):
                rec[key] = folder

    def _restart_ptp(self) -> dict:
        """PTP serves the whole Pi: on a dual_camera Pi only camera 0
        restarts it, so a restart sent to both doesn't run twice."""
        if not self.is_primary_instance:
            return {"status": "skipped",
                    "message": "PTP on this Pi is managed by camera 0"}
        return self.ptp.restart()


    def reboot(self) -> None:
        os.system("sudo reboot now")

    def restart_service(self) -> dict:
        """Restart the saviour service. Sends ack before restarting so the controller hears it."""
        import threading
        import time as _time
        def _do_restart():
            self.communication.send_status({
                "type": "cmd_ack",
                "command": "restart_service",
                "result": "success",
                "output": "Service restarting…",
            })
            _time.sleep(1)
            # Its own unit: on a dual_camera Pi camera 1 restarts alone,
            # camera 0 (saviour.service) takes camera 1 with it (PartOf).
            subprocess.run(["sudo", "systemctl", "restart", service_unit()])
        threading.Thread(target=_do_restart, daemon=True, name="saviour-restart").start()
        return {"result": "started"}


    def update_saviour(self, controller_url: str = "", force: bool = True) -> dict:
        """Download and apply a staged update from the controller's HTTP endpoint.

        The controller serves the package at GET /update/package.  After rsync
        the service restarts itself so the ZMQ command thread returns first.

        Refused while recording, and abandoned (nothing installed, no restart)
        if a recording starts during the download: an update sent just before
        a session start was applied 12 s into it and restarted both cameras
        of a dual_camera Pi (2026-12-11).
        """
        if self._recording_active():
            return {"result": "error",
                    "output": "Recording -- not updating mid-session. Update after "
                              "the session stops."}
        if self._build_pinned() and not force:
            return {"result": "error",
                    "output": "Pinned (update.pinned): not updating automatically."}
        import shutil
        import threading
        import urllib.request
        import zipfile

        def _progress(stage: str, **extra) -> None:
            """Intermediate report for the web UI's update modal (result
            "progress"; only "success"/"error" end the update)."""
            self.communication.send_status({
                "type": "cmd_ack", "command": "update_saviour",
                "result": "progress", "stage": stage, **extra})

        def _do_update():
            work_dir = None
            try:
                if not controller_url:
                    raise ValueError("controller_url parameter is required")
                if not self._take_update_lock():
                    # Camera 0's process applies it and restarts both.
                    _progress("sibling", output=(
                        "Another module process on this Pi is applying the "
                        "update; this one restarts with it."))
                    return

                pkg_url = f"{controller_url.rstrip('/')}/update/package"
                self.logger.info(f"Downloading update from {pkg_url}")

                # On disk, not /tmp: /tmp is a RAM disk half the Pi's memory
                # (496 MB on a 1 GB Pi), and the zip plus its contents
                # didn't fit (ENOSPC, update never applied).
                work_dir = tempfile.mkdtemp(prefix=UPDATE_WORK_PREFIX,
                                            dir=UPDATE_WORK_PARENT)
                tmp_zip = os.path.join(work_dir, "saviour_update.zip")
                # Retry download — the controller may be mid-restart when we
                # first try, so back off and retry before giving up.
                last = {"pct": -1, "t": 0.0}

                def _hook(blocks: int, block_size: int, total: int) -> None:
                    # Every 5 % or 2 s, whichever first, so a slow link still moves.
                    import time as _t
                    done = blocks * block_size
                    pct = min(100, int(done * 100 / total)) if total > 0 else None
                    now = _t.monotonic()
                    if pct is not None and pct < 100 and pct - last["pct"] < 5 \
                            and now - last["t"] < 2:
                        return
                    if pct is None and now - last["t"] < 2:
                        return
                    last.update(pct=pct if pct is not None else last["pct"], t=now)
                    _progress("downloading", pct=pct, bytes=done,
                              total=total if total > 0 else None)

                for _attempt in range(1, 6):
                    try:
                        _progress("downloading", pct=0, attempt=_attempt)
                        urllib.request.urlretrieve(pkg_url, tmp_zip, reporthook=_hook)
                        break
                    except Exception as _dl_err:
                        if _attempt == 5:
                            raise
                        import time as _t
                        self.logger.warning(
                            f"Download attempt {_attempt} failed ({_dl_err}); "
                            f"retrying in 15s"
                        )
                        _progress("retrying", attempt=_attempt,
                                  output=f"Download failed ({_dl_err}); retrying in 15 s")
                        _t.sleep(15)

                if not zipfile.is_zipfile(tmp_zip):
                    raise ValueError("Downloaded file is not a valid ZIP archive")

                if self._recording_active():
                    raise RuntimeError(
                        "A recording started during the download -- update "
                        "abandoned, nothing installed. Update after the session.")
                _progress("unpacking")
                extract_dir = os.path.join(work_dir, "extract")
                os.makedirs(extract_dir)
                extract_preserving_permissions(tmp_zip, extract_dir)

                contents = os.listdir(extract_dir)
                source = extract_dir
                if (len(contents) == 1
                        and os.path.isdir(os.path.join(extract_dir, contents[0]))):
                    source = os.path.join(extract_dir, contents[0])

                _progress("installing")
                subprocess.run([
                    "rsync", "-a",
                    "--chown=pi:pi",
                    "--exclude=env/",
                    "--exclude=.git/",
                    f"{source}/",
                    f"{INSTALL_DIR}/",
                ], check=True)

                # rsync has no --delete (local state lives in the install
                # dir), so drop only files the previous package installed.
                try:
                    from src.modules.update_manifest import (
                        package_files,
                        remove_dropped_files,
                    )
                    removed = remove_dropped_files(
                        INSTALL_DIR, package_files(source))
                    if removed:
                        self.logger.info(
                            f"Removed {len(removed)} file(s) the update dropped: "
                            f"{', '.join(removed[:20])}")
                except Exception as e:
                    self.logger.warning(f"Dropped-file cleanup failed: {e}")

                # Modules are offline, so new deps can't be installed here;
                # name any the update needs for a manual online install.
                try:
                    missing = missing_dependencies(INSTALL_DIR)
                except Exception as e:
                    self.logger.warning(f"Dependency check failed: {e}")
                    missing = []
                if missing:
                    self.logger.warning(
                        "Update needs Python packages that aren't installed "
                        f"(install with internet access): {', '.join(missing)}"
                    )

                # Delete the work dir now: the restart below kills this
                # process, and a `finally` still deleting 250 MB then left
                # the rest behind on every update.
                shutil.rmtree(work_dir, ignore_errors=True)
                work_dir = None
                self.logger.info("Update applied — restarting module service")
                self.communication.send_status({
                    "type": "cmd_ack",
                    "command": "update_saviour",
                    "result": "success",
                    "output": "Update applied — module is restarting...",
                })
                import time as _time
                _time.sleep(2)
                # The Pi's primary unit: on a dual_camera Pi that restarts
                # both camera processes (saviour-cam1 is PartOf it).
                subprocess.Popen(["sudo", "systemctl", "restart", PRIMARY_UNIT])

            except Exception as e:
                self.logger.error(f"SAVIOUR update failed: {e}")
                self.communication.send_status({
                    "type": "cmd_ack",
                    "command": "update_saviour",
                    "result": "error",
                    "output": str(e),
                })
            finally:
                if work_dir:
                    shutil.rmtree(work_dir, ignore_errors=True)
                # Leftovers of the old /tmp layout (a failed update kept
                # ~500 MB of RAM disk).
                for old in ("/tmp/saviour_update.zip",
                            "/tmp/saviour_update_extract"):
                    try:
                        if os.path.isdir(old):
                            shutil.rmtree(old, ignore_errors=True)
                        elif os.path.exists(old):
                            os.remove(old)
                    except OSError:
                        pass

        threading.Thread(target=_do_update, daemon=True, name="saviour-update").start()
        return {"result": "started", "output": "Update download started."}


    def apply_ssh_access(self, controller_ip: str = "") -> dict:
        """Re-fetch the controller's SSH CA public key and revocation list
        and apply them to sshd (`saviour-config --apply-ssh`), so a new CA or
        a revoked certificate reaches this module now rather than at its next
        mend. Sent by the controller's `saviour-config --push-ssh`. Only
        touches sshd's certificate trust; recording is unaffected."""
        if controller_ip:
            _remember_controller_ip(controller_ip, self.logger)

        def _do_apply():
            ok, output = self._run_apply_ssh()
            self.communication.send_status({
                "type": "cmd_ack", "command": "apply_ssh_access",
                "result": "success" if ok else "error", "output": output,
            })

        threading.Thread(target=_do_apply, daemon=True, name="ssh-access").start()
        return {"result": "started", "output": "Fetching SSH CA from the controller."}

    def _run_apply_ssh(self, quiet_failure: bool = False) -> tuple[bool, str]:
        """`saviour-config --apply-ssh`, one at a time. Returns (ok, output).
        `quiet_failure` logs a failure at info, for an attempt that will be
        retried."""
        lock = self.__dict__.setdefault("_ssh_sync_lock", threading.Lock())
        with lock:
            try:
                result = subprocess.run(
                    ["sudo", "/usr/local/bin/saviour-config", "--apply-ssh"],
                    capture_output=True, text=True, timeout=60, check=False)
            except Exception as e:
                self.logger.error(f"SSH settings sync failed: {e}")
                return False, str(e)
        output = (result.stdout or result.stderr or "").strip()[-500:]
        ok = result.returncode == 0
        (self.logger.info if ok or quiet_failure else self.logger.warning)(
            f"SSH settings: {output}")
        return ok, output

    def _sync_ssh_access_soon(self) -> None:
        """On every connection to a controller: fetch its SSH CA and login
        mode in the background (plans/ssh-certificate-auth.md phase 5). A new
        module, or one whose controller just set a CA and restarted, is then
        in step without a push or mend. Idempotent and cheap: no change, no
        sshd reload.

        Waits and retries: the module's ZMQ link can come up before the
        controller's web server does (desk fleet 2026-10-16: connected 0.5 s
        before Flask served), and the settings come from the web server."""
        if not self.is_primary_instance:
            return  # sshd is Pi-wide: camera 0's process keeps it in step
        def _sync():
            for i, delay in enumerate(SSH_SYNC_DELAYS_S):
                time.sleep(delay)
                ok, _out = self._run_apply_ssh(
                    quiet_failure=i < len(SSH_SYNC_DELAYS_S) - 1)
                if ok:
                    return

        threading.Thread(target=_sync, daemon=True, name="ssh-sync").start()

    def _take_update_lock(self) -> bool:
        """One update at a time per Pi (two module processes on a dual_camera
        Pi both get update_saviour). Held until this process exits, which the
        update's own service restart does. True also when locking itself
        fails: only a lock held by the other process skips the update."""
        try:
            import fcntl
            fh = open(UPDATE_LOCK_FILE, "a+")
        except (ImportError, OSError) as e:
            self.logger.debug(f"update lock unavailable ({e}); updating anyway")
            return True
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            fh.close()
            self.logger.info("Update already being applied by another process on this Pi")
            return False
        except OSError as e:
            self.logger.debug(f"update lock failed ({e}); updating anyway")
        self._update_lock_fh = fh
        return True

    def run_mend(self, reboot: bool = False) -> dict:
        """Run mend.sh to repair/refresh this device's dependencies, config,
        and systemd unit file, then restart the service.

        Typically sent by the controller as a deliberate follow-up after
        `update_saviour` (once the module has reconnected post-update) --
        unlike update_saviour, which only rsyncs new code, mend.sh also
        regenerates saviour.service via `saviour-config --regenerate-service`
        to match whatever variant/path layout the new code landed at (see
        the "Blocking prerequisite" note in CLAUDE.md's Architectural
        concerns section), so a code change that renames/moves a variant
        folder needs both commands, not just update_saviour alone.

        Args:
            reboot: pass --reboot to mend.sh so it reboots the device itself
                iff a reboot-dependent step (NVMe APST, PSU_MAX_CURRENT)
                actually changed something this run. Without it, mend.sh
                exits 10 when a reboot is pending and this method reports
                result "reboot_required" (still a success -- the mend ran).
        """
        import threading

        def _do_mend():
            try:
                mend_script = os.path.join(INSTALL_DIR, "mend.sh")
                if not os.path.isfile(mend_script):
                    raise FileNotFoundError(f"mend.sh not found at {mend_script}")
                # Run mend in its OWN transient systemd unit. As a plain child
                # of this process it lived in saviour.service's cgroup, and
                # mend's "regenerate + restart saviour.service" step made
                # systemd kill the whole cgroup -- mend included -- mid-run,
                # leaving the service stopped. Detached, mend outlives the
                # restart; its outcome is in /var/log/saviour-mend.log.
                argv = ["sudo", "systemd-run", f"--unit={MEND_UNIT}", "--collect",
                        "--quiet", "--setenv=HOME=/root", "bash", mend_script]
                if reboot:
                    argv.append("--reboot")
                self.logger.info(f"Starting mend.sh as systemd unit {MEND_UNIT}")
                result = subprocess.run(argv, capture_output=True, text=True,
                                        timeout=30, check=False)
                if result.returncode != 0:
                    err = (result.stderr or result.stdout or "").strip()
                    if "already" in err.lower():
                        raise RuntimeError("mend.sh is already running on this module")
                    raise RuntimeError(f"could not start mend.sh: {err[-500:]}")
                self.communication.send_status({
                    "type": "cmd_ack",
                    "command": "run_mend",
                    "result": "success",
                    "output": (f"mend.sh started as detached unit {MEND_UNIT}"
                               f"{' (reboots if needed)' if reboot else ''}; the "
                               "service restarts when it finishes -- see "
                               "/var/log/saviour-mend.log"),
                })
            except Exception as e:
                self.logger.error(f"run_mend failed: {e}")
                self.communication.send_status({
                    "type": "cmd_ack",
                    "command": "run_mend",
                    "result": "error",
                    "output": str(e),
                })

        threading.Thread(target=_do_mend, daemon=True, name="saviour-mend").start()
        return {"result": "started", "output": "mend.sh started"}


    def _build_pinned(self) -> bool:
        """update.pinned: a developer trying a fix on this Pi. The controller
        then leaves its build alone (shown everywhere as a warning)."""
        try:
            return bool(self.config.get("update.pinned", False))
        except Exception:  # noqa: BLE001
            return False

    def build_info(self) -> dict:
        return {"build": self.build, "build_pinned": self._build_pinned(),
                "missing_packages": list(self._missing_packages)}

    def _recording_active(self) -> bool:
        """True while a session records. `self.is_recording` alone is only
        set by subclasses that manage it themselves (ttl, rfid); camera and
        microphone modules leave it False and the Recording component's flag
        is the real one, so guards that must refuse mid-session check both."""
        component = getattr(self, "recording", None)
        return bool(self.is_recording or getattr(component, "is_recording", False))

    @command()
    def change_module_type(self, new_type: str = "") -> dict:
        """Reprovision this Pi as another module type (the web UI's
        "Change type" action). Two steps, both saviour-config:

        1. ``--prepare-module-type`` here, waiting for it: checks the type
           and installs the new type's apt packages before anything changes,
           so a module without internet fails with nothing touched.
        2. ``--set-module-type`` in a detached systemd unit (like run_mend):
           writes TYPE= and runs the usual --apply, which resets this
           module's config to the new type's defaults, renames the host,
           rewrites the service and restarts it. It comes back under a new
           id (``<new_type>_<mac>``). Outcome in /var/log/saviour-config.log.
        """
        new_type = str(new_type or "").strip()
        if self._recording_active():
            return {"result": "error",
                    "output": "Can't change type while recording -- stop the session first."}
        if not new_type:
            return {"result": "error", "output": "No module type given."}
        if new_type == self.module_type:
            return {"result": "error", "output": f"Already a {new_type} module."}
        new_id = self.generate_module_id(new_type)

        def _ack(result: str, output: str) -> None:
            self.communication.send_status({
                "type": "cmd_ack", "command": "change_module_type",
                "result": result, "output": output,
                "new_type": new_type, "new_module_id": new_id})

        def _do_change():
            try:
                prep = subprocess.run(
                    ["sudo", SAVIOUR_CONFIG, "--prepare-module-type", new_type],
                    capture_output=True, text=True, timeout=900, check=False)
                if prep.returncode != 0:
                    err = (prep.stderr or prep.stdout or "").strip()[-500:]
                    self.logger.warning(f"change_module_type {new_type} refused: {err}")
                    _ack("error", err or "saviour-config refused the change")
                    return
                argv = ["sudo", "systemd-run", f"--unit={RETYPE_UNIT}", "--collect",
                        "--quiet", "--setenv=HOME=/root",
                        SAVIOUR_CONFIG, "--set-module-type", new_type]
                self.logger.info(f"Changing module type {self.module_type} -> {new_type} "
                                 f"(systemd unit {RETYPE_UNIT})")
                run = subprocess.run(argv, capture_output=True, text=True,
                                     timeout=30, check=False)
                if run.returncode != 0:
                    err = (run.stderr or run.stdout or "").strip()
                    if "already" in err.lower():
                        err = "A type change is already running on this module"
                    _ack("error", f"could not start the type change: {err[-500:]}")
                    return
                _ack("success", f"Reconfiguring as {new_type}; the module restarts and "
                                f"comes back as {new_id} with {new_type} defaults.")
            except Exception as e:
                self.logger.error(f"change_module_type failed: {e}")
                _ack("error", str(e))

        threading.Thread(target=_do_change, daemon=True, name="module-retype").start()
        return {"result": "started",
                "output": f"Preparing to become a {new_type} module (installing anything it needs)."}


    @command()
    def scan_hardware(self) -> dict:
        """What's attached to this Pi and which module types that suggests
        (``saviour-config --hardware-scan``), for the Change type dialog.
        Read-only. The scan takes up to ~10 s (``rpicam-hello --list-cameras``),
        so it runs in a thread and the result comes as a second cmd_ack."""
        def _scan():
            ack = {"type": "cmd_ack", "command": "scan_hardware",
                   "current_type": self.module_type}
            try:
                run = subprocess.run(["sudo", SAVIOUR_CONFIG, "--hardware-scan"],
                                     capture_output=True, text=True, timeout=60,
                                     check=False)
                scan = json.loads(run.stdout.strip().splitlines()[-1])
                ack.update(result="success", items=scan.get("items", []),
                           suggested=scan.get("suggested", []))
            except Exception as e:      # old saviour-config, timeout, bad JSON
                self.logger.warning(f"scan_hardware failed: {e}")
                ack.update(result="error", output=f"hardware scan failed: {e}")
            self.communication.send_status(ack)

        threading.Thread(target=_scan, daemon=True, name="hardware-scan").start()
        return {"result": "started"}


    def _handle_set_config(self, **kwargs) -> dict:
        return self.set_config(kwargs, persist=True)


    def setup_logger_file_handling(self) -> None:
        # Add file handler if none exists
        if not self.logger.handlers:
            # Add file handler for persistent logging (useful when running as systemd service)
            try:
                # Create logs directory if it doesn't exist
                log_dir = self.config.get("logging.directory", "/var/log/saviour")
                os.makedirs(log_dir, exist_ok=True)

                # Generate log filename with module info
                log_filename = f"{self.module_type}_{self.module_id}.log"
                log_filepath = os.path.join(log_dir, log_filename)

                # Get config values for rotation
                max_bytes = self.config.get("logging.max_file_size_mb", 10) * 1024 * 1024
                backup_count = self.config.get("logging.backup_count", 5)

                # Add file handler with rotation
                from logging.handlers import RotatingFileHandler
                file_handler = RotatingFileHandler(
                    log_filepath,
                    maxBytes=max_bytes,
                    backupCount=backup_count
                )
                file_handler.setLevel(logging.INFO)
                self.logger.addHandler(file_handler)

                self.logger.info(f"File logging enabled: {log_filepath}")
                self.logger.info(f"Log rotation: max {max_bytes//(1024*1024)}MB, keep {backup_count} backups")

            except Exception as e:
                # If file logging fails, log the error but don't crash
                self.logger.warning(f"Failed to setup file logging: {e}")
                self.logger.info("Continuing with console logging only")
        else:
            self.logger.info("Logger file handler was not set up as handlers already exist")


    def configure_module(self, updated_keys: list[str] | None) -> None:
        self.logger.info(f"Received notification that module config changed, calling configure_module() with keys {updated_keys}")

        # Check for special keys
        export_keys = ["export.max_bitrate_mb", "export.max_burst_kb", "export.share_ip", "export.share_path", "export.share_username", "export.share_password"]
        should_reconfigure_samba = False
        for key in export_keys:
            if key in updated_keys:
                should_reconfigure_samba = True
        if should_reconfigure_samba:
            self.logger.info("Reconfiguring samba")
            self.export._samba_settings_changed()

        if "module.group" in updated_keys:
            self.communication.group_changed()

        self.configure_module_special(updated_keys)


    @abstractmethod
    def configure_module_special(self, updated_keys: list[str] | None):
        """Gets called when module specific configuration changes e.g. framerate for a camera - allows modules to update their settings when they change"""
        self.logger.warning("No implementation provided for abstract method configure_module")


    def when_controller_discovered(self, controller_ip: str, controller_port: int):
        """Callback when controller is discovered via zeroconf"""
        self.logger.info(f"Network manager informs that controller was discovered at {controller_ip}:{controller_port}")
        if not self._discovery_lock.acquire(blocking=False):
            self.logger.info("Controller discovery already in progress — skipping duplicate event")
            return
        try:
            self._when_controller_discovered_inner(controller_ip, controller_port)
        finally:
            self._discovery_lock.release()

    def _when_controller_discovered_inner(self, controller_ip: str, controller_port: int):
        self.logger.info("Module will now initialize the necessary managers")


        # If already connected to any controller (same or different), tear down
        # cleanly before re-initialising.  A same-IP update means the controller
        # restarted; its ZMQ sockets are new and we must reconnect from scratch.
        if self.communication.controller_ip:
            self.logger.info("Existing controller connection found, disconnecting before reconnecting")
            self.controller_disconnected()

        try:

            # 2. Connect communication manager
            self.logger.info("Connecting communication manager to controller")
            if not self.communication.connect(controller_ip, controller_port):
                raise Exception("Failed to connect communication manager")
            self.logger.info("Communication manager connected to controller")
            # For saviour-config --apply-ssh, which fetches the SSH CA from here.
            _remember_controller_ip(controller_ip, self.logger)
            self._sync_ssh_access_soon()

            # 3. Start command listener
            self.logger.info("Requesting communication manager to start command listener")
            if not self.communication.start_command_listener():
                raise Exception("Failed to start command listener")
            self.logger.info("Command listener started")

            # 4. Start heartbeats if module is running
            if self.is_running:
                self.logger.info("Requesting health manager to start heartbeats")
                self.health.start_heartbeats()
                self.logger.info("Heartbeats started")

            # 5. Start
            self.logger.info("Starting PTP manager")
            self.ptp.start()

            self.logger.info("Controller connection and initialization complete")

            self.is_connected_to_controller = True

            self.check_interrupted_recordings()

        except Exception as e:
            self.logger.error(f"Error during controller initialization: {e}")
            # Clean up any partial initialization
            self.communication.cleanup()
            self.file_transfer = None
            raise


    def controller_disconnected(self):
        """Callback when controller is disconnected"""
        # Deregister the controller and wait for it to come back; a recording
        # keeps going (below).
        self.logger.info("Controller disconnected")

        self.is_connected_to_controller = False

        # A recording carries on without the controller (decided 2026-12-09):
        # segments, the low-disk stop and a set duration still run here, and
        # the controller takes the recording over when it is back. (TTL and
        # RFID used to stop after 120 s; cameras and mics never did.)
        if self._recording_active():
            self.logger.warning(
                "Controller lost while recording; recording continues until "
                "the controller is back")

        # Stop heartbeats before cleaning up communication
        self.health.stop_heartbeats()

        # Clean up communication manager (this will recreate ZMQ context and sockets)
        self.communication.cleanup()

        # Clean up file transfer
        self.file_transfer = None
        self.is_streaming = False

        self.logger.info("Controller disconnection cleanup complete, ready for reconnection")

    """Recording methods"""
    @abstractmethod
    def _start_new_recording(self) -> bool:
        """To be implemented by subclasses"""
        pass


    @abstractmethod
    def _start_next_recording_segment(self) -> bool:
        """To be implemented by subclasses"""
        pass


    @abstractmethod
    def _stop_recording(self) -> bool:
        """To be implemented by subclasses"""
        pass


    def _check_recording_alive(self) -> tuple[bool, str | None]:
        """Module-specific liveness check for an in-progress recording --
        e.g. a capture thread that died unexpectedly (microphone) or the
        capture pipeline having gone silent (camera). Distinct from the
        readiness checks in self.checks, which only run pre-flight and
        actively fail while recording (see _check_recording).

        Default: nothing to check. Override in a subclass that owns
        something worth watching; not abstract because most module types
        (TTL, RFID) have no equivalent signal.

        Returns (True, None) if healthy, or (False, detail) if not.
        """
        return True, None


    """File IO"""
    def _check_file_exists(self, filename: str) -> bool:
        """Check if a file exists in the recording folder."""
        if filename in os.listdir(self.facade.get_recording_folder()):
            return True
        else:
            return False


    @command()
    def list_recordings(self):
        """List all recorded files with metadata and send to controller"""
        try:
            recordings = [] # TODO: Get recordings here

            # Send status response
            self.communication.send_status({
                "type": "recordings_list",
                "recordings": recordings
            })

            return recordings

        except Exception as e:
            self.logger.error(f"Error listing recordings: {e}")
            # Send error status but don't re-raise the exception
            try:
                self.communication.send_status({
                    "type": "recordings_list_failed",
                    "error": str(e)
                })
            except Exception as send_error:
                self.logger.error(f"Error sending failure status: {send_error}")
            # Return empty list instead of re-raising
            return []


    def list_commands(self):
        """
        Return the names of zmq commands that the module understands.
        """
        return list(self.command.commands.keys())


    # Start and stop functions
    def start(self) -> bool:
        """
        Start the module.

        This method should be overridden by the subclass to implement specific module initialization logic.

        Returns:
            bool: True if the module started successfully, False otherwise.
        """
        self.logger.info(f"Starting {self.module_type} module {self.module_id}")
        if self.is_running:
            self.logger.info("Module already running")
            return False

        # Earlier updates' leftover work dirs, in the background (GBs on an
        # SD card take a while; start-up shouldn't wait for it).
        def _clean_update_leftovers():
            removed = clean_stale_update_dirs()
            if removed:
                self.logger.info(
                    f"Removed {len(removed)} leftover update dir(s) from "
                    f"{UPDATE_WORK_PARENT}")
        threading.Thread(target=_clean_update_leftovers, daemon=True,
                         name="update-leftovers").start()

        # Wait for proper network connectivity (DHCP-assigned IP)
        if not self._wait_for_network_ready():
            self.logger.error("Failed to get proper network connectivity")
            return False

        # Register service with proper IP address
        if not self.network.register_service():
            self.logger.error("Failed to register service")
            return False

        self.is_running = True
        self.start_time = timestamps.iso()
        self.status_led.start()
        self.logger.info(f"Module started at {self.start_time}")

        # Update start time in command handler
        self.command.start_time = self.start_time

        # Start command listener thread if controller is discovered
        if self.network.controller_ip:
            self.logger.info(f"Attempting to connect to controller at {self.network.controller_ip}")
            # Connect to the controller
            self.communication.connect(
                self.network.controller_ip,
                self.network.controller_port
            )
            self.communication.start_command_listener()

            # Start PTP only if it's not already running
            if not self.ptp.running:
                time.sleep(0.1)
                self.ptp.start()

            # Start sending heartbeats
            time.sleep(1)
            self.health.start_heartbeats()

        return True


    def _wait_for_network_ready(self, check_interval: float = 2.0) -> bool:
        """
        Wait for a DHCP-assigned LAN IP (192.168.x / 10.0.x) on any interface.

        Bounded by ``network._network_ready_wait_secs`` (default 120s); returns
        False on timeout so ``start()`` can fail cleanly and let
        ``saviour.service`` (``Restart=always``) retry, rather than blocking
        the module's ``start()`` forever. Previously ``while True:`` with no
        exit — the exact hang the controller-side wait was already fixed for.

        Args:
            check_interval: Time between checks in seconds (default: 2.0)

        Returns:
            bool: True once a LAN IP appears, False if the deadline passes first.
        """
        max_wait = self.config.get("network._network_ready_wait_secs", 120)
        self.logger.info(
            f"Waiting up to {max_wait}s for proper network connectivity"
        )

        deadline = time.monotonic() + max_wait
        attempts = 0

        while time.monotonic() < deadline:
            attempts += 1

            try:
                # Get all IP addresses
                result = subprocess.run(['hostname', '-I'],
                                      capture_output=True, text=True, timeout=5)

                if result.returncode == 0:
                    ip_addresses = result.stdout.strip().split()

                    # Check for proper DHCP-assigned IP (192.168.x.x)
                    for ip in ip_addresses:
                        if ip.startswith('192.168.') or ip.startswith('10.0.'):
                            self.logger.info(f"Network ready! Got IP: {ip} (attempt {attempts})")
                            return True

                    # Log current IPs for debugging
                    if ip_addresses:
                        self.logger.info(f"Attempt {attempts}: Current IPs: {ip_addresses}")
                    else:
                        self.logger.info(f"Attempt {attempts}: No IP addresses found")

                else:
                    self.logger.warning(f"Attempt {attempts}: hostname -I failed: {result.stderr}")

            except subprocess.TimeoutExpired:
                self.logger.warning(f"Attempt {attempts}: hostname -I timed out")
            except Exception as e:
                self.logger.warning(f"Attempt {attempts}: Error checking network: {e}")

            # Wait before next check
            time.sleep(check_interval)

        self.logger.error(
            f"No LAN IP (192.168.x / 10.0.x) after {max_wait}s — abandoning this "
            f"start() attempt; saviour.service will retry."
        )
        return False


    def stop(self) -> bool:
        """
        Stop the module.

        This method should be overridden by the subclass to implement specific module shutdown logic.

        Returns:
            bool: True if the module stopped successfully, False otherwise.
        """
        self.logger.info(f"Stopping {self.module_type} module {self.module_id} at {timestamps.iso()}")
        if not self.is_running:
            self.logger.info("Module already stopped")
            return False

        try:
            # First: Clean up command handler (stops streaming and thread)
            self.logger.info("Cleaning up command handler...")
            self.command.cleanup()

            # Second: Stop the health manager (and its heartbeat thread)
            self.logger.info("Stopping health manager...")
            self.health.stop_heartbeats()

            # Fourth: Stop the service manager (doesn't use ZMQ directly)
            self.logger.info("Cleaning up network manager...")
            self.network.cleanup()

            # Fifth: Stop the communication manager (ZMQ cleanup)
            self.logger.info("Cleaning up communication manager...")
            self.communication.cleanup()

        except Exception as e:
            self.logger.error(f"Error stopping module: {e}")
            return False

        self.status_led.stop()

        # Confirm the module is stopped
        self.is_running = False
        self.logger.info(f"Module stopped at {timestamps.iso()}")
        return True


    @command()
    def test_status_led(self, pin=None, seconds=3):
        """Config card's Test button: fast-blink the status LED (the card's
        chosen pin, saved or not). Refused while recording, when the light
        is showing that."""
        if getattr(self.recording, "is_recording", False):
            return {"result": "error",
                    "message": "Recording: the LED is showing that now"}
        return self.status_led.test(pin, seconds)

    def _status_led_state(self) -> str:
        if getattr(self.recording, "is_recording", False):
            return ON
        if getattr(self, "hardware_fault", None):
            return BLINK
        return OFF

    def generate_session_id(self, module_id="unknown"):
        """Start a new session for a module"""
        timestamp = timestamps.stamp()
        return f"REC_{timestamp}_{module_id}" # Generate a new session ID


    def _shutdown(self):
        """Shut down the module"""
        try:
            # Ack before shutdown — the command dispatcher sends its ack after
            # the handler returns, but the process is killed by systemd before
            # that happens, so we must send it here while the socket is alive.
            self.communication.send_status({
                "type": "cmd_ack",
                "command": "shutdown",
                "result": "success",
            })
            if self.stop():
                subprocess.run(["sudo", "shutdown", "now"])
            else:
                self.logger.error("Failed to stop module, not shutting down system")
        except Exception as e:
            self.logger.exception(f"Error during shutdown: {e}")


    """Config Methods"""
    @command()
    def get_config(self):
        response = {
            "config": self.config.get_all()
        }
        self.logger.debug(f"Returning config with {len(response['config'])} keys")
        return response

    @staticmethod
    def _journal(args: list, timeout: int = 15) -> str:
        """Run a journalctl query, returning stdout or a short error string.
        Never raises: a bug report should collect whatever it can."""
        try:
            r = subprocess.run(
                ["journalctl", "--no-pager", *args],
                capture_output=True, text=True, timeout=timeout, check=False,
            )
            if r.returncode == 0:
                return r.stdout or "(no output)"
            return f"journalctl {' '.join(args)} rc={r.returncode}: {r.stderr.strip()}"
        except Exception as e:
            return f"journalctl {' '.join(args)} failed: {e}"

    def get_diagnostics(self) -> dict:
        """Collect logs and sanitised config for a controller-initiated bug report.

        Includes the previous boot's service + kernel logs so a module reboot
        or hang has a chance of being diagnosable after the fact — provided
        persistent journald is enabled (setup.sh / mend.sh do this) and the
        service user can read the kernel journal.
        """
        return {
            "result": "success",
            "logs": self._journal(
                ["-u", service_unit(), "-n", "3000",
                 "--output=short-precise"]),
            "logs_prevboot": self._journal(
                ["-u", service_unit(), "-b", "-1", "-n", "1000",
                 "--output=short-precise"]),
            "kernel_prevboot": self._journal(["-k", "-b", "-1", "-n", "2000"]),
            "boots": self._journal(["--list-boots"]),
            "config": _sanitise_config(self.config.get_all()),
            "module_type": self.module_type,
            "version": self.version,
        }


    @command()
    def set_config(self, config: dict, persist: bool = True) -> bool:
        """
        Set the entire configuration from a dictionary

        Args:
            config: Dictionary containing the new configuration
            persist: Whether to persist the changes to the config file

        Returns:
            True if successful, False otherwise
        """
        # Redact before logging — this path carries share_password on the
        # set_export_config route.
        if isinstance(config, dict):
            self.logger.info(
                f"set_config: {len(config)} key(s), persist={persist}")
            self.logger.debug(f"set_config values: {_sanitise_config(config)}")
        try:
            # Validate that config is a dictionary
            if not isinstance(config, dict):
                self.logger.error(f"set_config called with non-dict argument: {type(config)}")
                return False

            # Use the config manager's merge method to update the config
            self.config.set_all(config, persist=persist)
            return {"result": "success", "config": self.config.get_all()}
        except Exception as e:
            self.logger.error(f"Error setting all config: {e}")
            return {"result": f"Error setting all config: {e}"}


    @command()
    def reset_config(self) -> dict:
        """
        Reset config to defaults (base + module defaults) and reconfigure the module.
        Returns the new config so the controller can confirm the reset.
        """
        self.logger.info("reset_config called — restoring defaults")
        self.config.reset_to_defaults()
        # Re-register the configure_module callback (reset rebuilds the dict in-place
        # but the callback reference on the Config object is preserved).
        module_keys = list(getattr(self.config, 'module_config_keys', []))
        self.configure_module(module_keys)
        return {"config": self.config.get_all()}


    @command()
    def set_export_config(self, share_ip: str, share_username: str, share_password: str, share_path: str = "") -> dict:
        """
        Update the export (Samba) credentials sent by the controller.

        The controller is the single authority for the export destination
        (the per-module "manual" override was removed 2026-08-28) — it re-sends
        these on discovery/reconnect and on any change, so they don't need to
        survive a config reset.
        """
        self.logger.info(f"set_export_config called — updating share_ip to {share_ip}, share_path to {share_path!r}")

        self.config.set("export.share_ip", share_ip)
        self.config.set("export.share_username", share_username)
        self.config.set("export.share_password", share_password)
        if share_path:
            self.config.set("export.share_path", share_path)

        return {"result": "success"}


    def _get_required_disk_space_mb(self) -> float:
        """
        Get the required disk space in MB for this module.
        Reads from config with fallback to default.

        Returns:
            float: Required disk space in MB (default: 100MB)
        """
        return self.config.get("module.required_disk_space_mb", 100.0)


    def _get_ptp_offset_threshold_us(self) -> float:
        """
        Get the maximum acceptable PTP offset in microseconds.
        Reads from config with fallback to default.

        Returns:
            float: Maximum acceptable PTP offset in microseconds (default: 1000μs = 1ms)
        """
        return self.config.get("module.ptp_offset_threshold_us", 1000000.0)


    """Ready to record checks"""
    def _perform_module_specific_checks(self) -> tuple[bool, str]:
        """
        Perform module-specific readiness checks.
        Subclasses should override this method to add their own validation.

        Args:
            checks: Dictionary to store check results

        Returns:
            tuple: (ready: bool, error_msg: str or None)
        """
        self.logger.info(f"Performing {self.module_type} specific checks")
        for check in self.module_checks:
            self.logger.info(f"Running {check.__name__}")
            result, message = check()
            if result == False:
                self.logger.info(f"A check failed: {check.__name__}, {message}")
                return False, message
                break # Exit loop on first failed check
        return True, f"{self.module_type} checks passed"


    @check()
    def _check_running(self) -> tuple[bool, str]:
        if not self.is_running:
            return False, "Module is not running"
        else:
            return True, "Module is running"


    @check()
    def _check_readwrite(self) -> tuple[bool, str]:
        try:
            self.logger.debug(f"Checking can write to {self.facade.get_recording_folder()}")
            if not os.path.exists(self.facade.get_recording_folder()):
                os.makedirs(self.facade.get_recording_folder(), exist_ok=True)
            self.logger.debug("Created folder OK")
            # Test write access
            test_file = os.path.join(self.facade.get_recording_folder(), '.test_write')
            self.logger.debug(f"Going to write to test file {test_file}")
            with open(test_file, 'w') as f:
                self.logger.debug(f"Opened test file {f}")
                f.write('test')
            self.logger.debug("Removing test file")
            os.remove(test_file)
            return True, "Recording folder writable"
        except PermissionError as e:
            return False, f"Permission error: {e}"
        except OSError as e:
            return False, f"OSError during write/delete test: {e}"
        except Exception as e:
            return False, f"Recording folder not writable: {e}"


    @check()
    def _check_diskspace(self) -> tuple[bool, str]:
        try:
            statvfs = os.statvfs(self.facade.get_recording_folder())
            free_bytes = statvfs.f_frsize * statvfs.f_bavail
            free_mb = free_bytes / (1024 * 1024)
            required_mb = self._get_required_disk_space_mb()
            if free_mb >= required_mb:
                return True, f"Sufficient disk space: {free_mb:.1f}MB free (need at least {required_mb:.1f}MB)"
            return False, f"Insufficient disk space: {free_mb:.1f}MB free (need at least {required_mb:.1f}MB)"
        except Exception as e:
            return False, f"Cannot check disk space: {e!s}"


    @check()
    def _check_ptp(self) -> tuple[bool, str]:
        # TODO: Add check for frequency offset as well as time offset
        try:
            ptp_status = self.ptp.get_status()
            # Check if PTP offset is reasonable (configurable threshold)
            max_offset_us = self._get_ptp_offset_threshold_us()
            last_offset = ptp_status["last_offset"]
            if last_offset is None:
                return False, "PTP reporting Nonetype offsets - may need time to settle"
            if abs(last_offset) > max_offset_us:
                return False, f"PTP not synchronized: offset {last_offset}μs (max: {max_offset_us}μs)"
            else:
                return True, f"PTP synchronised to {ptp_status['last_offset']}μs"
        except Exception as e:
            return False, f"PTP check failed: {e}"


    @check()
    def _check_recording(self) -> tuple[bool, str]:
        # _recording_active, not is_recording: cameras and mics record
        # through the Recording component and never set is_recording.
        if self._recording_active():
            return False, "Module is currently recording"
        else:
            return True, "Module not currently recording"


    @check()
    def _check_export(self) -> tuple[bool, str]:
        # share_ip, not password, is the real "has anything been configured
        # at all" signal -- a blank password is a legitimate configuration
        # for a guest-access share (see export.py's _mount_share() and
        # web.py's ensure_export_share_mounted(), both of which already fall
        # back to "guest" auth when username is empty). Gating on password
        # here would hard-fail readiness for a working guest share before
        # ever attempting the mount below.
        share_ip = self.config.get("export.share_ip", "")
        if not share_ip:
            return False, (
                "No export destination — set the share on the Controller "
                "(Settings → Controller → Export); it pushes to every module"
            )

        password   = self.config.get("export.share_password", "")
        share_path = self.config.get("export.share_path", "controller_share")
        username   = self.config.get("export.share_username", "saviour_module")
        mount_point = self.export.mount_point
        _CHECK_TIMEOUT_S = 8
        # Several modules pressing "Check Ready" at once all hit the controller's
        # Samba server within the same instant; smbd can transiently refuse or
        # stall a connection under that simultaneous-connect burst even though
        # the share is otherwise healthy. A single attempt made a random one or
        # two modules fail every time; retry like export.py's _mount_share does.
        _CHECK_MOUNT_MAX_ATTEMPTS = 3
        _CHECK_MOUNT_RETRY_DELAY_S = 1.5

        os.makedirs(mount_point, exist_ok=True)

        already_mounted = os.path.ismount(mount_point)
        mounted_for_check = False

        def _mount() -> tuple[bool, str]:
            """Mount the share, retrying transient failures; return (success, err)."""
            # Same guest-auth fallback as export.py's _mount_share() and
            # web.py's ensure_export_share_mounted() -- a blank username
            # means a guest-access share, not "no credentials configured"
            # (that case already returned above via the share_ip check).
            auth = f"username={username},password={password}" if username else "guest"
            last_err = "unknown error"
            for attempt in range(1, _CHECK_MOUNT_MAX_ATTEMPTS + 1):
                try:
                    r = subprocess.run(
                        [
                            "sudo", "mount", "-t", "cifs",
                            f"//{share_ip}/{share_path}", mount_point,
                            "-o", f"{auth},uid=pi,gid=pi,file_mode=0664,dir_mode=0775,cache=none",
                        ],
                        capture_output=True, text=True, timeout=_CHECK_TIMEOUT_S,
                    )
                    if r.returncode == 0:
                        return True, ""
                    last_err = r.stderr.strip() or "unknown error"
                except subprocess.TimeoutExpired:
                    last_err = f"mount timed out after {_CHECK_TIMEOUT_S}s"
                if attempt < _CHECK_MOUNT_MAX_ATTEMPTS:
                    time.sleep(_CHECK_MOUNT_RETRY_DELAY_S)
            return False, f"Cannot mount //{share_ip}/{share_path}: {last_err}"

        def _test_write() -> tuple[bool, str]:
            test_path = os.path.join(mount_point, ".saviour_check")
            try:
                with open(test_path, "w") as f:
                    f.write("check")
                os.remove(test_path)
                return True, ""
            except OSError as e:
                return False, str(e)

        # Surfaced whenever a failure here could plausibly be fleet-wide NAS/SMB
        # contention rather than a genuinely broken share: an unstaggered
        # fleet-wide "Check Ready" fails this write/delete step across most of
        # a 20-module fleet against a healthy share (fixed at the dispatch
        # side too, see web.py's
        # check_ready handler -- this message is a backstop for whatever
        # contention the staggering doesn't fully absorb, e.g. a very large
        # fleet or a slow NAS).
        _CONTENTION_HINT = (
            "If several modules checked readiness at the same moment, this "
            "can be transient NAS/share contention rather than a real fault "
            "— try Check Ready again."
        )

        try:
            if not already_mounted:
                ok, err = _mount()
                if not ok:
                    return False, err
                mounted_for_check = True

            ok, write_err = _test_write()
            if ok:
                return True, f"Controller share //{share_ip}/{share_path} reachable and writable"

            # Write failed — either a stale CIFS connection left over from a
            # previous export session, or a mount that reported success but
            # isn't actually serving a working share yet (e.g. controller's
            # Samba was mid-restart). Attempt a lazy unmount and fresh remount
            # either way, but only if no export is currently active (we must
            # not pull the rug from live I/O).
            if not self.export.exporting:
                subprocess.run(
                    ["sudo", "umount", "-l", mount_point],
                    capture_output=True, timeout=5,
                )
                ok, remount_err = _mount()
                if not ok:
                    return False, (
                        f"Stale mount, remount failed: {remount_err} "
                        f"(original write error: {write_err}). {_CONTENTION_HINT}"
                    )
                mounted_for_check = True
                ok, write_err2 = _test_write()
                if ok:
                    return True, (
                        f"Controller share //{share_ip}/{share_path} reachable "
                        f"and writable (remounted stale connection)"
                    )
                return False, (
                    f"Write still failing after remount: {write_err2}. {_CONTENTION_HINT}"
                )

            return False, (
                f"Export check failed: write test failed ({write_err}) while an "
                f"export is currently active, so the mount was left untouched "
                f"rather than remounted."
            )

        except subprocess.TimeoutExpired:
            return False, f"Mount timed out after {_CHECK_TIMEOUT_S}s — controller unreachable?"
        except Exception as e:
            return False, f"Export check failed: {e}"
        finally:
            if mounted_for_check and os.path.ismount(mount_point):
                subprocess.run(["sudo", "umount", mount_point], capture_output=True, timeout=10)


    def _run_checks(self):
        self.logger.info("Running checks...")
        checks = {}
        for check in self.checks:
            self.logger.info(f"Running {check.__name__}")
            result, message = check()
            checks[check.__name__] = result, message
            if result == False:
                self.logger.info(f"A check failed: {check.__name__}, {message}")
                return False, message
                break # Exit loop on first failed check

        result, message = self._perform_module_specific_checks()
        if result == False:
            self.logger.info(f"Check failed {result} {message}")
            return result, message

        self.logger.info("ALL CHECKS PASSED")
        return True, "All tests passed" # Everything passed


    def validate_readiness(self) -> dict:
        try:
            result, message = self._run_checks()
        except Exception as e:
            result, message = False, f"Error running readiness checks: {e}"
        return {
            'ready': result,
            'timestamp': time.time(),
            'message': message
        }


    def check_interrupted_recordings(self):
        files = self.check_recordings()
        if len(files["pending"]) == 0:
            return

        self.logger.warning(f"Module has only just booted but incomplete recordings are present. Will attempt to export {len(files['pending'])} files.")

        incomplete_files = files["pending"]
        for file in incomplete_files:
            self.logger.info(f"Backing up {file}")

            # Rename file to indicate that it is a partial recording
            filename, filetype = file.split(".")
            current_filepath = f"{self.facade.get_recording_folder()}/{file}"
            new_filepath = f"{self.facade.get_recording_folder()}/{filename}_PARTIAL.{filetype}"
            os.rename(current_filepath, new_filepath)

            # Get session name from filename
            session_name = self.facade.get_session_from_filename(filename)
            file_start_date = self.facade.get_start_time_from_filename(filename)[0:8]

            # Create export path
            export_path = f"{session_name}/{file_start_date}/{self.facade.get_module_name()}"

            self.logger.info(f"Staging file for export: {new_filepath} from session {session_name}")
            self.facade.stage_file_for_export(new_filepath)
            self.facade.export_staged(export_path)


    def start_export(self, export_path: str = None) -> dict:
        """Handle a start_export command from the controller.

        Spawns a background thread to perform the actual export so the command
        listener is not blocked.  The thread sends export_complete or
        export_failed when done so the controller can dispatch the next module.
        """
        if self.export.exporting:
            self.logger.warning("start_export received but already exporting")
            return {"result": "error", "message": "Already exporting"}
        threading.Thread(
            target=self._run_export,
            args=(export_path,),
            daemon=True
        ).start()
        return {"result": "accepted"}

    def _run_export(self, export_path: str) -> None:
        """Background thread: run export and report outcome to controller."""
        try:
            session_results = self.facade.export_staged(export_path)
            # Determine success based on the triggered session only —
            # stale files from other sessions failing should not taint this result.
            triggered_session = export_path.split('/', maxsplit=1)[0] if export_path and '/' in export_path else export_path
            success = session_results.get(triggered_session, False)
            if success:
                self.facade.send_status({
                    "type": "export_complete",
                    "export_path": export_path
                })
            else:
                self.facade.send_status({
                    "type": "export_failed",
                    "export_path": export_path
                })
        except Exception as e:
            self.logger.exception(f"Error in export thread: {e}")
            self.facade.send_status({
                "type": "export_failed",
                "export_path": export_path,
                "error": str(e)
            })

    def check_recordings(self) -> dict:
        recordings_folder = self.facade.get_recording_folder()
        to_export_folder = self.facade.get_to_export_folder()
        exported_folder = self.facade.get_exported_folder()

        pending_files = os.listdir(recordings_folder)
        to_export_files = os.listdir(to_export_folder)
        exported_files = os.listdir(exported_folder)

        files = {
            "pending": pending_files,
            "to_export": to_export_files,
            "exported": exported_files
        }
        return files


    @command()
    def report_recording_state(self, session_name: str = None) -> dict:
        """Remotely-callable summary of this module's local recording
        pipeline state (pending/to_export/exported), grouped by session and
        reduced to counts/sizes/timestamps -- never raw filenames. Polled by
        the controller so the Recordings page can show something meaningful
        for a session that's still running, including habitat's 16-module,
        weeks-long deployments where "wait until stopped" isn't workable.
        """
        return self.facade.summarize_recording_state(session_name)



    """Helper functions"""
    def _watchdog_alive(self) -> tuple[bool, str | None]:
        """Keep-alive gate for the systemd watchdog. Attributes may not exist
        yet during __init__; only loops that are running are judged."""
        now = time.monotonic()
        health = getattr(self, "health", None)
        if health is not None and getattr(health, "heartbeats_active", False):
            stalled = now - getattr(health, "heartbeat_progress_monotonic", now)
            if stalled > self._WATCHDOG_HEARTBEAT_STALL_S:
                return False, f"heartbeat loop stalled for {stalled:.0f}s"
        comms = getattr(self, "communication", None)
        if comms is not None and getattr(comms, "command_listener_running", False):
            stalled = now - getattr(comms, "listener_progress_monotonic", now)
            if stalled > self._WATCHDOG_COMMAND_STALL_S:
                return False, (f"command listener stuck for {stalled:.0f}s "
                               f"(last: {str(getattr(comms, 'last_command', ''))[:40]})")
        return True, None

    def generate_module_id(self, module_type: str) -> str:
        """Generate a module ID based on the module type and the MAC address"""
        # mac = hex(uuid.getnode())[2:]  # Gets MAC address as hex, removes '0x' prefix (old method, led to MAC changing)
        mac = self.get_mac_address("eth0")
        short_id = mac[-4:]  # Takes last 4 characters
        # One module per camera on a dual_camera Pi: "dual_camera_5e4fc1".
        # No separator before the index, so the controller's type-from-ID
        # (rsplit on "_") and export's short ID (last "_" part) still work.
        index = getattr(self, "instance_index", None)
        if index is not None and module_type == self.module_type:
            short_id = f"{short_id}c{index}"
        return f"{module_type}_{short_id}"  # e.g., "camera_5e4f"


    def get_mac_address(self, interface="eth0"):
        """Retreive mac address on specified interface, default eth0."""
        try:
            with open(f"/sys/class/net/{interface}/address") as f:
                return f.read().strip().replace(":", "")
        except FileNotFoundError:
            return None


    def get_utc_time(self, timestamp: int):
        if not timestamp:
            timestamp = time.time()
        strtime = datetime.datetime.utcfromtimestamp(timestamp).strftime("%Y%m%d-%H%M%S")
        return strtime


    def get_utc_date(self, timestamp: int):
        strdate = datetime.datetime.utcfromtimestamp(timestamp).strftime("%Y%m%d")
        return strdate


    def _get_version(self) -> str:
        """Get the current saviour version.

        Prefers src/__version__.py (updated by ZIP deploys) over git describe
        (which is stale after a ZIP deploy because .git is excluded from rsync).
        """
        version_file = "/usr/local/src/saviour/src/__version__.py"
        try:
            import re as _re
            with open(version_file) as _f:
                _m = _re.search(r'__version__\s*=\s*["\']([^"\']+)["\']', _f.read())
                if _m:
                    vers = _m.group(1)
                    self.logger.info(f"Retrieved version: {vers}")
                    return vers
        except Exception:
            pass
        try:
            s = subprocess.run(
                ["git", "-c", "safe.directory=/usr/local/src/saviour", "describe", "--tags"],
                cwd="/usr/local/src/saviour",
                capture_output=True,
                text=True,
                check=True
            )
            vers = s.stdout.strip()
            self.logger.info(f"Retrieved version: {vers}")
        except subprocess.CalledProcessError as e:
            vers = "UNKNOWN_VERSION"
            self.logger.error(f"Error getting saviour version: {e.stderr.strip()}")
        return vers


    def _parse_version(self, long_version: str) -> str:
        # Take a long version e.g. v0.1.6-6-g15d6e731 and convert to 0.1.6
        parts = long_version.split(".")
        if parts[0].startswith("v"):
            v1 = parts[0][1]
        else:
            v1 = parts[0]

        v2 = parts[1]

        v3 = parts[2].split("-")[0]

        vers = f"{v1}.{v2}.{v3}"

        return vers
