#!/usr/bin/env python3
"""
SAVIOUR Controller

This script serves as the main controller for the habitat system, providing:
- Precise time synchronisation (PTP master) for all connected modules
- Module discovery, monitoring, and health checks
- Recording session management and control
- Data collection and packaging in NWB format

Author: Andrew SG
Created: 11/11/2025
"""

import contextlib
import os
import sys

from dotenv import load_dotenv

load_dotenv()
sys.path.append(os.path.dirname(os.path.dirname(os.path.dirname(__file__))))
import logging  # for logging and debugging
import threading
import time
from abc import ABC, abstractmethod
from collections import deque
from typing import Any  # for type hinting

# Check if running under systemd
is_systemd = os.environ.get('INVOCATION_ID') is not None

# Setup logging ONCE for all modules
if is_systemd:
    # Under systemd, let it handle timestamps
    format_string = '%(levelname)s - %(name)s - %(message)s'
else:
    # When running directly, include timestamps
    format_string = '%(asctime)s - %(levelname)s - %(name)s - %(message)s'

# Setup logging ONCE for all additional classes that log
logging.basicConfig(
    level=logging.INFO,
    format=format_string
)

# Networking and synchronization

# Local managers
from src.controller.communication import Communication
from src.controller.config import Config
from src.controller.export_queue import ExportQueue
from src.controller.facade import ControllerFacade
from src.controller.firewall_status import firewall_status
from src.controller.health import Health
from src.controller.modules import Modules
from src.controller.network import Network
from src.controller.notify import Notifier
from src.controller.nwb_export import NwbJobs
from src.controller.nwb_export import register_socket_handlers as register_nwb_handlers
from src.controller.ping_monitor import PingMonitor
from src.controller.protocol_library import ProtocolLibrary
from src.controller.protocol_library import (
    register_socket_handlers as register_protocol_handlers,
)
from src.controller.ptp import PTP, PTPRole
from src.controller.quick_setup import QuickSetupStore
from src.controller.quick_setup import (
    register_socket_handlers as register_quick_setup_handlers,
)
from src.controller.recording import Recording
from src.controller.rig_check import RigMonitor
from src.controller.session_groups import (
    register_socket_handlers as register_session_group_handlers,
)
from src.controller.sound_library import SoundLibrary
from src.controller.sound_library import register as register_sound_library
from src.controller.ttl_lines import TTLLineStore
from src.controller.ttl_lines import (
    register_socket_handlers as register_ttl_line_handlers,
)
from src.controller.web import Web
from src.shared import sd_watchdog
from src.shared.netlink import LinkStats

# Module status messages held while the controller is being built (see
# Controller.__init__); a fleet's first few seconds of heartbeats fit easily.
EARLY_STATUS_MAX = 1000


def resolve_listen_host(listen_on: str | None, lan_ip: str) -> str:
    """Address controller services listen on, from interface.listen_on.

    "lan" (default) -> the validated eth0 address; "all" -> "*" (every
    interface, the pre-B2 behaviour); anything else is used as a literal
    address. Returned in ZMQ form ("*" rather than "0.0.0.0").
    """
    value = (listen_on or "lan").strip()
    if value == "lan":
        return lan_ip
    if value in ("all", "*", "0.0.0.0"):
        return "*"
    return value


# Habitat Controller Class
class Controller(ABC):
    """
    Base class for SAVIOUR controller devices.
    """
    def __init__(self):
        """Initialize the controller with default values

        Instantiates the following:
        - A logger
        - A config manager, which initially loads the config file and sets up the config object which the controller can use to get parameters
        - A network manager, which initially registers a zeroconf network and (passively, as part of zeroconf object) starts a thread to browse for module networks
        - A communication manager, which initially starts a thread to listen for status and data updates from modules
        - A PTP manager, which initally defines the ptp4l and phc2sys arguments based on the role of the controller and will later start a thread
        - A web manager, which hosts a flask based webapp GUI
        - A health monitor, which then has it's start monitoring method called to start a thread to monitor the health of the modules
        """

        # Setup logging
        self.logger = logging.getLogger(__name__)
        # systemd watchdog first (src/shared/sd_watchdog.py): a frozen
        # interpreter is restarted rather than left serving nothing.
        sd_watchdog.start(logger=self.logger)
        self.logger.info("Initializing managers")

        # Initialize config manager
        self.config = Config()

        self._setup_logging()

        # Control flags
        self.is_running = True  # Add flag for listener thread

        # Managers
        self.network = Network(self.config)
        self.network.on_module_discovered = self.on_module_discovered
        self.network.on_module_removed = self.on_module_removed
        # Listen on the eth0 (PoE LAN) address only, so the unauthenticated
        # ZMQ bus and the web UI are never served on wlan0 (roadmap B2).
        self.listen_host = resolve_listen_host(
            self.config.get("interface.listen_on", "lan"), self.network.ip)
        self.logger.info(f"Controller services listening on {self.listen_host}")
        # Before Communication: its constructor starts the listener thread,
        # and a module reconnecting during the (slow) Web init otherwise hit
        # handle_status_update with no self.modules yet ("'HabitatController'
        # object has no attribute 'modules'", basic->habitat switch 2026-11-05).
        self.modules = Modules()
        # Communication's listener starts in its constructor, before Web,
        # Health, the facade and the variant's own state exist, so a status
        # arriving now ("'BasicController' object has no attribute 'web'",
        # every restart since 2026-11-16) is held and replayed, in order, at
        # the top of start(), once the whole controller (variants included)
        # is built.
        self._status_gate = threading.Lock()
        self._status_ready = False
        self._early_status: deque[tuple[str, str]] = deque(maxlen=EARLY_STATUS_MAX)
        self._early_status_dropped = 0
        self.communication = Communication(
            status_callback=self._on_status, bind_host=self.listen_host)
        self.communication.hello_callback = self._on_module_hello
        self.ptp = PTP(role=PTPRole.MASTER, config=self.config)
        self.web = Web(self.config)
        self.web.host = "0.0.0.0" if self.listen_host == "*" else self.listen_host
        self.health = Health(self.config)
        self.recording = Recording()
        self.export_queue = ExportQueue(self.config)
        # module_id -> latest sync_selftest_result (docs/AV_SYNC_TEST.md)
        self.sync_selftest_results: dict = {}
        self.notifier = Notifier(self.config)
        self.facade = ControllerFacade(self)
        # RTT to every host on the rig network (System -> Network tab).
        self.ping_monitor = PingMonitor(targets=self.facade.network_ping_targets)
        self.link_stats = LinkStats("eth0")
        # Named session protocols (TTL Protocol designer), every variant.
        self.protocol_library = ProtocolLibrary()
        register_protocol_handlers(self.web.socketio, self.protocol_library,
                                   require_auth=self.web._require_auth,
                                   logger=self.logger)
        # Sound files for sound modules, analysed on upload and mirrored to
        # every sound module (plans/sound-library.md).
        self.sound_library = SoundLibrary()
        self.push_sound_library = register_sound_library(
            self.web, self.sound_library, protocols=self.protocol_library,
            get_modules=self.modules.get_modules,
            send_command=self.communication.send_command,
            controller_url=self._own_url, logger=self.logger)
        threading.Thread(target=self._seed_sound_presets, daemon=True,
                         name="sound-presets").start()
        # TTL lines confirmed on the acquisition system (Open Ephys etc.) and
        # the last alignment that proved them (plans/ttl-applications-ephys-sync.md).
        self.ttl_lines = TTLLineStore()
        register_ttl_line_handlers(self.web.socketio, self.ttl_lines,
                                   get_modules=self.modules.get_modules,
                                   require_auth=self.web._require_auth,
                                   logger=self.logger)
        # Last run of the on-demand Quick setup walkthrough (plans/rig-quick-setup.md).
        self.quick_setup = QuickSetupStore()
        register_quick_setup_handlers(self.web.socketio, self.quick_setup,
                                      is_admin=self.web._is_authenticated,
                                      logger=self.logger)
        # NWB export from Post-processing (plans/nwb-export.md): install the
        # NWB venv on demand, run conversions as child processes.
        self.nwb_jobs = NwbJobs(
            self.config.get("export.mount_path", "/home/pi/controller_share"),
            busy_check=self._nwb_busy_reason,
            on_update=lambda job: self.web.socketio.emit("nwb_job", job),
            logger=self.logger)
        register_nwb_handlers(self.web.socketio, self.nwb_jobs,
                              is_admin=self.web._is_authenticated,
                              get_session=self._session_record,
                              logger=self.logger)
        register_session_group_handlers(
            self.web.socketio,
            self.config.get("export.mount_path", "/home/pi/controller_share"),
            is_admin=self.web._is_authenticated, logger=self.logger)
        # Expected hardware for this rig type (plans/rig-expected-hardware.md):
        # re-evaluated every few seconds, changes pushed as `rig_check`.
        self.rig_monitor = RigMonitor(
            get_config=self.config.get_all,
            get_modules=self.modules.get_modules,
            get_health=self.health.get_module_health,
            emit=self.web.socketio.emit,
            send_alert=lambda **kw: self.facade.send_alert(**kw),
            logger=logging.getLogger("rig_check"),
        )

        # Register facade/callbacks
        self.network.facade = self.facade
        self.health.facade = self.facade
        self.communication.facade = self.facade
        self.web.facade = self.facade
        self.modules.facade = self.facade
        self.recording.facade = self.facade
        self.export_queue.facade = self.facade
        self.config.on_controller_config_change = self.on_controller_config_change

        # If export.share_ip already points at an external NAS from a
        # previous session (e.g. habitat's //192.168.1.2/habitat_recording),
        # re-establish the controller's own local mount of it on every boot
        # -- otherwise the session-detail file browser/downloads would show
        # 0 files until an operator happened to re-save the export config.
        # Also run on every live export.* change -- see
        # save_controller_config/sync_export_to_all in web.py.
        self.web.ensure_export_share_mounted()

        # Controller state
        self.start_time = None
        # Uptime is measured on the monotonic clock: the wall clock can be
        # stepped by NTP/phc2sys after the service starts.
        self.start_monotonic = None

        # Start health monitoring
        self.logger.info("Starting health monitoring thread")
        self.health.start_monitoring()


    def on_controller_config_change(self, updated_keys: list[str] | None) -> None:
        self.logger.info(f"Received notification that controller config changed, calling configure_controller() with keys {updated_keys}")
        self.configure_controller(updated_keys)


    @abstractmethod
    def configure_controller(self, updated_keys: list[str] | None):
        """Gets called when controller specific configuration changes - allows controllers to update their specific settings when they change"""
        self.logger.warning("No implementation provided for abstract method configure_controller")


    def _register_special_socket_events(self, socketio):
        """
        Use this in __init__() to add new socketio event handlers.

        Example:
        @socketio.on("special_event")
        def handle_special_event(data):
            print("Received special event:", data)
            socketio.emit("special_response", {"status": "ok"})
        """
        raise NotImplementedError


    def _remove_module(self, module_id: str):
        self.logger.info(f"Removing {module_id}")
        self.modules.remove_module(module_id)
        self.health.remove_module(module_id)
        self.logger.info(f"New list: {self.modules.get_modules().keys()}")
        self.communication.send_command(module_id, "shutdown", {})


    def _on_module_hello(self, module_id: str) -> None:
        """A known module said hello again: its service restarted (or its
        socket reconnected) faster than the offline timeout, so the cached
        config may be from its previous run (seen 2026-12-07: ttl_2904 came
        back from a deploy with status keys the controller never saw). Ask
        for it afresh (no cached config: the heartbeat trigger asks)."""
        if self.modules.has_config(module_id):
            self.logger.info(f"{module_id} reconnected: requesting its config")
            self.communication.send_command(module_id, "get_config", {})

    def _on_status(self, topic: str, data: str) -> None:
        """Communication's status callback: held until start() (see __init__)."""
        with self._status_gate:
            if not self._status_ready:
                if len(self._early_status) == self._early_status.maxlen:
                    self._early_status_dropped += 1
                self._early_status.append((topic, data))
                return
        self.handle_status_update(topic, data)

    def _nwb_busy_reason(self) -> str | None:
        """Why an NWB export shouldn't start now (a session recording or
        exporting), as for compose renders."""
        from src.controller import compose
        try:
            return compose.any_session_busy_reason(
                self.recording.get_recording_sessions(), self.export_queue.snapshot())
        except Exception:                                   # noqa: BLE001 -- not ready: don't block
            return None

    def _session_record(self, session_name: str) -> dict | None:
        """A session's record as a dict (start/end times for the NWB file)."""
        s = self.recording.get_recording_sessions().get(session_name)
        if s is None:
            return None
        if isinstance(s, dict):
            return s
        from dataclasses import asdict, is_dataclass
        return asdict(s) if is_dataclass(s) else dict(vars(s))

    def _release_early_status(self) -> None:
        """Replay statuses held during construction, then pass new ones
        straight through. Replayed under the gate, so a status arriving
        meanwhile waits and is handled after them, keeping the order."""
        with self._status_gate:
            held = list(self._early_status)
            self._early_status.clear()
            if held:
                dropped = (f" ({self._early_status_dropped} oldest dropped)"
                           if self._early_status_dropped else "")
                self.logger.info(f"Replaying {len(held)} module status message(s) "
                                 f"received during startup{dropped}")
            for topic, data in held:
                self.handle_status_update(topic, data)
            self._status_ready = True

    def handle_status_update(self, topic: str, data: str):
        """Handle a status update from a module"""
        module_id = topic.split('/')[1] # get module id from topic
        if self.modules.is_removed(module_id):
            return
        try:
            import json
            status_data = json.loads(data)
            status_type = status_data.get('type', 'unknown')
            # Web layer first: browser forwarding plus the variant's own types
            # (e.g. APA's arduino_state). Its return value says whether anything
            # there handled the message, so the fallback below doesn't call a
            # handled type "unknown". (A single dispatch table replacing these
            # two match blocks is in plans/backlog.md.)
            web_handled = self.web.handle_module_status(module_id, status_data)
            # Any message from a module proves it is reachable — refresh the
            # heartbeat timer so busy modules (e.g. mid-recording) are not
            # incorrectly declared offline just because they missed a periodic send.
            self.health.touch_heartbeat(module_id)
            match status_type:
                case 'heartbeat':
                    self.modules.check_status(module_id, status_data)
                    self.health.update_module_health(module_id, status_data)
                    # If we have no config for this module yet (e.g. it restarted and
                    # the initial get_config was sent before its ZMQ socket was ready),
                    # request it now that we know ZMQ comms are working.
                    if not self.modules.has_config(module_id):
                        self.logger.info(f"No config stored for {module_id}, requesting via heartbeat trigger")
                        self.communication.send_command(module_id, "get_config", {})

                case 'recordings_list':
                    self.logger.info(f"Recordings list received from {module_id}")

                case 'sync_selftest_result':
                    self.sync_selftest_results[module_id] = status_data
                    for label, r in (status_data.get('microphones') or {}).items():
                        self.logger.info(
                            f"{module_id} sync self-test {label}: "
                            f"{r.get('detected', 0)}/{r.get('n', 0)} buzzes detected, "
                            f"mean {r.get('mean_ms')} ms, sd {r.get('std_ms')} ms")
                    if status_data.get('status') != 'ok':
                        self.logger.warning(
                            f"{module_id} sync self-test failed: "
                            f"{status_data.get('message')}")
                    publish = getattr(self.web, '_publish_api_event', None)
                    if publish:
                        publish('sync_selftest_result',
                                {'module_id': module_id, **status_data})

                case 'status':
                    self.logger.info(f"{module_id} sent status type message likely response to get status command")
                    self.modules.check_status(module_id, status_data)
                    self.health.update_module_health(module_id, status_data)

                case 'export_ready':
                    export_path = status_data.get('export_path', '')
                    file_count = status_data.get('file_count', 0)
                    self.logger.info(f"{module_id} has {file_count} file(s) ready to export → {export_path}")
                    self.facade.enqueue_export(
                        module_id, export_path,
                        staged_bytes=status_data.get('bytes_total'),
                        file_count=file_count)

                case 'export_progress':
                    self.facade.export_progress(module_id, status_data)

                case 'export_integrity_fault':
                    self.facade.export_integrity_fault(module_id, status_data)

                case 'export_complete':
                    export_path = status_data.get('export_path', '')
                    self.logger.info(f"{module_id} completed export of {export_path}")
                    self.facade.export_complete(module_id, export_path)

                case 'export_failed':
                    export_path = status_data.get('export_path', '')
                    self.logger.warning(f"{module_id} failed to export {export_path}")
                    self.facade.export_failed(module_id, export_path)

                case 'recording_started':
                    self.logger.info(f"{module_id} has started recording")
                    self.modules.notify_recording_started(module_id, status_data)
                    self.facade.module_recording_started(module_id)

                case 'recording_stopped':
                    reason = status_data.get('reason', 'operator')
                    self.logger.info(
                        f"{module_id} has stopped recording (reason: {reason})")
                    self.modules.notify_recording_stopped(module_id, status_data)
                    self.facade.module_stopped(module_id)
                    if reason != 'operator':
                        self.facade.module_self_stopped(module_id, status_data)
                    # Apply any FrameSync role change deferred while recording.
                    self.facade.reconcile_framesync()

                case 'camera_crop_updated' | 'module_config_updated':
                    # The module changed its own config: a crop changes
                    # camera.width/height (the output follows the crop's
                    # aspect); sync_selftest stores AudioMoth offsets. Take
                    # the module's config as the new target -- otherwise it
                    # reads as a FAILED sync and a later config save would
                    # push the old values back.
                    config_data = status_data.get('config')
                    if config_data and not status_data.get('error'):
                        self.modules.adopt_module_config(module_id, config_data)

                case 'cmd_ack':
                    command = status_data.get('command', 'unknown')
                    result  = status_data.get('result', 'unknown')
                    self.logger.debug(f"{module_id} ack'd '{command}': {result}")

                    if command in ('get_config', 'reset_config'):
                        config_data = status_data.get('config', {})
                        if config_data:
                            self.logger.info(f"Config received from {module_id} via {command}")
                            self.modules.received_module_config(module_id, config_data)
                            # Command channel is confirmed working — push export creds now.
                            # Doing this here (not at discovery) avoids the PUB/SUB
                            # slow-joiner drop that happens when the module first connects.
                            creds = self.get_export_credentials()
                            if creds:
                                self.communication.send_command(module_id, "set_export_config", creds)
                            self.push_rfid_db_settings(module_id)
                            self.push_sound_library(module_id)

                    elif command == 'set_export_config':
                        if result == 'success':
                            self.modules.export_credentials_applied(
                                module_id, self.get_export_credentials())

                    elif command == 'set_config':
                        if result == 'success':
                            config_data = status_data.get('config')
                            if config_data:
                                self.modules.received_module_config(module_id, config_data)
                            else:
                                self.communication.send_command(module_id, "get_config", {})
                        else:
                            self.logger.error(f"set_config failed for {module_id}: {result}")
                            self.modules.handle_set_config_failed(module_id, result)

                    elif command == 'validate_readiness':
                        ready = status_data.get('ready', False)
                        message = status_data.get('message', 'No message...')
                        self.logger.info(f"Readiness validation response from {module_id}: {'ready' if ready else 'not ready'}")
                        if not ready:
                            self.logger.info(f"Full message from non-ready module: {message}")
                        self.modules.notify_module_readiness_update(module_id, ready, message)

                    elif command == 'get_health':
                        self.logger.info(f"Health response received from {module_id}")
                        self.modules.check_status(module_id, status_data)
                        self.health.update_module_health(module_id, status_data)
                        self.web.broadcast_module_health()
                        self.facade.handle_module_health_for_recovery(
                            module_id, bool(status_data.get("recording"))
                        )

                    elif command == 'get_diagnostics':
                        self.web.handle_diagnostics_ack(module_id, status_data)

                    elif command == 'report_recording_state':
                        self.modules.update_recording_state(module_id, status_data)
                        self.web.broadcast_recording_state_update(module_id, status_data)

                case 'recording_start_failed':
                    error = status_data.get('error', 'unknown')
                    if error == "Already recording":
                        # module_back_online re-issued start_recording to a module
                        # that was already mid-recording — treat it as a confirmation
                        # rather than a failure so the session stays ACTIVE.
                        self.logger.info(
                            f"{module_id} was already recording — treating as recording_started"
                        )
                        self.modules.notify_recording_started(module_id, {"recording": True})
                        self.facade.module_recording_started(module_id)
                    else:
                        self.logger.warning(f"{module_id} failed to start recording: {error}")
                        self.modules.notify_recording_stopped(module_id, status_data)

                case 'recording_stop_failed':
                    if status_data.get("error") == "Not recording":
                        self.modules.notify_recording_stopped(module_id, status_data)

                case "error":
                    message = status_data.get('message', 'No message...')
                    self.logger.warning(f"Received error from {module_id}: {message}")

                case 'streaming_started' | 'streaming_stopped':
                    self.logger.debug(f"{module_id}: {status_type}")

                case _:
                    if not web_handled:
                        self._log_unhandled_status_type(module_id, status_type)
        except Exception as e:
            self.logger.error(f"Error parsing status data for module {module_id}: {e}")


    def _log_unhandled_status_type(self, module_id: str, status_type: str) -> None:
        """Warn once per type: a module sending a type nothing handles usually
        sends it repeatedly (APA's arduino_state is 5/s), and one line is
        enough to point at the cause (e.g. a variant mismatch)."""
        seen = self.__dict__.setdefault("_unhandled_status_types", set())
        if status_type in seen:
            return
        seen.add(status_type)
        self.logger.warning(
            "No handler for status type %r (first from %s); further ones are not logged",
            status_type, module_id)


    def on_module_status_change(self, module_id: str, status: str):
        """Callback for when module status changes (online/offline)

        Args:
            module_id: String representing the module
            status: may be "online" or "offline"
        """
        self.logger.info("On module status change called")
        # Update the module tracker FIRST, then the recording side: the session
        # monitor thread reads online/RECORDING state from the tracker, and
        # updating it afterwards left a window where a session was in ERROR
        # for an offline module that still looked RECORDING, and the liveness
        # check would "recover" it by re-arming the unplugged module.
        if status in ("online", "offline"):
            self.modules.notify_module_online_update(module_id, status == "online")
        if status == "online":
            self.facade.module_back_online(module_id)
            # Module came back from offline — its cached config may be from a
            # previous run. Invalidate it so the frontend shows fresh data.
            self.modules.invalidate_config(module_id)
            self.logger.info(f"Requesting fresh config from {module_id} after coming back online")
            self.communication.send_command(module_id, "get_config", {})
        elif status == "offline":
            self.facade.module_offline(module_id)
        # A camera going offline may have been the FrameSync transmitter (needs a
        # replacement elected promptly) or a client (doesn't affect anyone else).
        # A camera coming back online may need correcting away from whatever role
        # it locally still remembers holding before it dropped. Safe to call
        # unconditionally — a no-op once every online camera's sync_mode already
        # matches its target.
        self.facade.reconcile_framesync()
        # Push updated health (including status field) so the frontend status dot
        # reflects the new state without waiting for the next get_health poll.
        self.web.broadcast_module_health()


    def _setup_logging(self):
        # Add logging file handler if none exists
        if not self.config.get("logging.file_logging", False):
            return

        if not self.logger.handlers:
            # Add file handler for persistent logging (useful when running as systemd network)
            try:
                # Create logs directory if it doesn't exist
                log_dir = self.config.get("logging.directory", "/var/log/habitat")
                os.makedirs(log_dir, exist_ok=True)

                # Generate log filename with module info
                log_filename = "controller.log"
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


    def stop(self) -> bool:
        """Stop the controller and clean up resources"""
        self.logger.info("Stopping controller...")

        try:
            # Stop all threads by setting flags
            self.is_running = False

            # Stop health monitoring
            self.logger.info("Stopping health monitoring")
            self.health.stop_monitoring()
            self.ping_monitor.stop()
            self.rig_monitor.stop()

            # Clean up health monitoring
            self.logger.info("Cleaning up module health tracking")
            self.health.clear_all_health()

            # Clean up network manager
            self.logger.info("Cleaning up network manager")
            self.network.cleanup()

            # Clean up communication manager
            self.logger.info("Cleaning up communication manager")
            self.communication.cleanup()

            # Give modules time to detect the controller is gone
            time.sleep(1)

            self.logger.info("Controller stopped successfully")
            return True

        except Exception as e:
            self.logger.error(f"Error stopping controller: {e}")
            return False


    def _check_firewall(self) -> None:
        """Log (and alert) if an untrusted interface such as wlan0 exists but
        the saviour-config firewall isn't in effect on it. Services already
        listen on eth0 only; this covers everything else on the box (sshd
        etc.) that still listens on every interface."""
        try:
            status = firewall_status()
        except Exception as e:
            self.logger.warning(f"Could not check firewall status: {e}")
            return
        if status["ok"] is False:
            self.logger.error(status["detail"])
            self.facade.send_alert(
                key="controller_firewall",
                title="Controller firewall not in effect",
                message=status["detail"],
            )
        elif status["ok"] is None:
            self.logger.warning(f"Firewall status unknown: {status['detail']}")
        else:
            self.logger.info(status["detail"])


    # Main methods

    def start(self) -> bool:
        """
        Start the controller.

        Returns:
            bool: True if the controller started successfully, False otherwise.

        Starts the following:
        - A PTP manager, which starts a thread to run ptp4l and phc2sys
        - A interface manager, which receives input from CLI or web interface and handles it (and may also be used to send commands to modules)
        - A forever loop to keep the main controller thread alive
        """
        self.logger.info("Starting controller")
        self.start_time = time.time()
        self.start_monotonic = time.monotonic()
        self._release_early_status()

        # Register controller network for module discovery
        self.logger.info("Registering controller service...")
        if not self.network.register_service():
            self.logger.error("Failed to register controller network")
            return False
        self.logger.info("Controller network registered successfully")

        # Start PTP
        self.logger.info("Starting PTP manager...")
        self.ptp.start() # This will start a thread to run ptp4l and phc2sys

        # Start the web interface
        if self.web:
            self.logger.info("Starting web interface")
            self.web.start() # This will start a thread to serve a webapp and listen for commands from user

            # Update web interface with initial module list
            if hasattr(self, 'modules'):
                self.web.update_modules(self.modules.get_modules())

        self._check_firewall()

        self.ping_monitor.start()
        self.rig_monitor.start()


        # Start the modules manager
        self.modules.start()

        # Resume any exports that were queued or in-flight when the controller last stopped
        self.export_queue.start()

        # Keep the main thread alive
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            self.logger.info("Keyboard interrupt received. Stopping controller...")
            self.stop()
            return False
        except Exception as e:
            self.logger.exception(f"Error in main thread: {e}")
            self.stop()
            return False

        return True


    def get_config(self, key: str, default: Any = None) -> Any:
        """
        Get a configuration value

        Args:
            key: Configuration key path (e.g., "controller.max_buffer_size")
            default: Default value if key doesn't exist

        Returns:
            Configuration value
        """
        return self.config.get(key, default)


    def set_config(self, key: str, value: Any, persist: bool = False) -> bool:
        """
        Set a configuration value

        Args:
            key: Configuration key path (e.g., "controller.max_buffer_size")
            value: Value to set
            persist: Whether to save to config file

        Returns:
            True if successful
        """

        # Update in config manager
        return self.config.set(key, value, persist)


    def on_module_discovered(self, module):
        """Callback for when a new module is discovered"""
        self.logger.info(f"Module discovered: {module.id}")
        if self.modules.is_removed(module.id):
            self.logger.info(f"Previously removed module {module.id} has reappeared — re-adding")
            self.modules.clear_removed(module.id)

        # Add module to health monitor with initial offline status
        # This allows the health monitor to track the module even before it sends heartbeat
        initial_health_data = {
            'timestamp': time.time(),
            'status': 'online',
            'cpu_temp': 0,
            'cpu_usage': 0,
            'memory_usage': 0,
            'uptime': 0,
            'disk_space': 0
        }
        self.health.update_module_health(module.id, initial_health_data)

        # Update web interface
        if hasattr(self, 'web'):
            self.web.update_modules(self.modules.get_modules())
            self.web.notify_module_update()


    def on_module_removed(self, module_id):
        """Callback for when a module sends an mDNS goodbye (graceful shutdown)."""
        self.logger.info(f"mDNS goodbye from {module_id} — marking offline immediately")
        self.health.force_offline(module_id)
        self.web.notify_module_update()


    def get_module_config(self, module_id: str):
        self.communication.send_command(module_id, "get_config", {})


    def get_module_configs(self):
        """Get the module configuration data for online modules only"""
        # Request config from all modules - refresh the config stored on controller
        self.logger.info("Sending get_config command to all modules")
        self.communication.send_command("all", "get_config", {})


    def get_rfid_db_settings(self) -> dict:
        """The rfid_db config section (long-term MariaDB for RFID reads),
        as sent to RFID modules by set_rfid_db_config."""
        section = self.config.get("rfid_db", {}) or {}
        try:
            port = int(section.get("port") or 3306)
        except (TypeError, ValueError):
            port = 3306
        return {
            "host": str(section.get("host", "") or "").strip(),
            "port": port,
            "database": str(section.get("database", "") or "").strip(),
            "username": str(section.get("username", "") or "").strip(),
            "password": str(section.get("password", "") or ""),
        }

    def _seed_sound_presets(self) -> None:
        """Add the stock stimulus sounds not offered before (rendering them
        takes a few seconds, so off the startup path) and tell the sound
        modules."""
        try:
            added = self.sound_library.seed_presets()
        except Exception as e:  # noqa: BLE001 -- never take startup down for presets
            self.logger.warning(f"Sound presets not added: {e}")
            return
        if added:
            self.logger.info(f"Sound library: added {len(added)} preset(s)")
            self.push_sound_library()

    def _own_url(self) -> str:
        """Where modules reach this controller's web server."""
        ip = "localhost"
        with contextlib.suppress(Exception):
            ip = self.network.ip or ip
        return f"http://{ip}:5000"

    def push_rfid_db_settings(self, module_id: str) -> bool:
        """Send the rfid_db settings to one module if it is an RFID module.
        Sent even when empty, so clearing the host on the controller turns a
        module's sync off. The module keeps them in a root-only file, so it
        syncs on its own after a reboot while the controller is down; this
        push (on every get_config ack, like the export credentials) keeps it
        current. Returns True if a command was sent."""
        module = self.modules.get_modules().get(module_id) or {}
        if module.get("type") != "rfid":
            return False
        self.communication.send_command(
            module_id, "set_rfid_db_config", self.get_rfid_db_settings())
        return True

    def get_export_credentials(self) -> dict:
        """
        Build the Samba credentials to push to modules.

        If the controller config contains export.share_ip (e.g. a separate NAS),
        that address and share_path are used.  Otherwise falls back to reading
        /etc/saviour/samba_credentials and using the controller's own IP.
        Returns an empty dict if neither source yields a usable address.
        """
        # Prefer an explicitly configured NAS target
        nas_ip = self.config.get("export.share_ip", "")
        if nas_ip:
            return {
                "share_ip": nas_ip,
                "share_path": self.config.get("export.share_path", "controller_share"),
                "share_username": self.config.get("export.share_username", ""),
                "share_password": self.config.get("export.share_password", ""),
            }

        # Fall back to controller-as-share using /etc/saviour/samba_credentials
        creds_path = "/etc/saviour/samba_credentials"
        try:
            username, password = self._read_samba_module_credentials(creds_path)
            return {
                "share_ip": self.network.ip,
                "share_path": self.config.get("samba.share_name", "controller_share"),
                "share_username": username,
                "share_password": password,
            }
        except FileNotFoundError:
            self.logger.warning(
                f"Samba credentials file not found at {creds_path} — "
                "module export config will not be pushed automatically"
            )
            return {}
        except Exception as e:
            self.logger.error(f"Failed to read export credentials: {e}")
            return {}


    @staticmethod
    def _read_samba_module_credentials(creds_path: str) -> tuple[str, str]:
        """
        Parse /etc/saviour/samba_credentials for the saviour_module machine
        account specifically.

        The file holds one block per Samba account (saviour_module, and
        optionally the human saviour_user/saviour_admin logins — see
        saviour-config's configure_samba_share()), each as a bare
        "username=<name>\\npassword=<pass>" pair. Modules must always
        authenticate as saviour_module, never the human accounts, so this
        scans for that specific block rather than taking whichever
        username=/password= pair happens to appear last in the file.
        """
        username = ""
        password = ""
        with open(creds_path) as f:
            in_module_block = False
            for line in f:
                line = line.strip()
                if line.startswith("username="):
                    in_module_block = line.split("=", 1)[1] == "saviour_module"
                elif line.startswith("password=") and in_module_block:
                    username = "saviour_module"
                    password = line.split("=", 1)[1]
                    break
        return username, password


    def get_controller_own_share_info(self) -> dict:
        """Return this controller's own Samba share details, ignoring any NAS override."""
        creds_path = "/etc/saviour/samba_credentials"
        username = ""
        password = ""
        try:
            username, password = self._read_samba_module_credentials(creds_path)
        except Exception:
            pass
        return {
            "share_ip": self.network.ip,
            "share_path": self.config.get("samba.share_name", "controller_share"),
            "share_username": username,
            "share_password": password,
        }


if __name__ == "__main__":
    controller = Controller()
    try:
        # Start the main loop
        controller.start()
    except KeyboardInterrupt:
        print("\nShutting down...")
        controller.stop()
    except Exception as e:
        print(f"\nError: {e}")
        controller.stop()
