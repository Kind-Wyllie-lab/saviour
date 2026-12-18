#!/usr/bin/env python3
"""
Module Facade

It provides an interface for module objects to interact with one another, e.g. the communication object getting module_id from the main program, or the export object querying controller_ip from the network object.

Author: Andrew SG
Created: 12/01/2026
"""

import logging
import os
import subprocess
from typing import Any


class ModuleFacade:
    def __init__(self, module):
        self.logger = logging.getLogger(__name__)
        self.logger.info("Instantiating ModuleAPI...")
        self.module = module


    """Getter Methods"""
    def get_module_id(self) -> str:
        return self.module.module_id


    def get_saviour_version(self) -> str:
        return self.module.version

    def get_build_info(self) -> dict:
        """build / build_pinned / missing_packages for the heartbeat."""
        return self.module.build_info()


    def get_module_name(self) -> str:
        return self.module.get_module_name()


    def get_module_type(self) -> str:
        return self.module.module_type


    def get_module_group(self) -> str:
        return self.module.get_module_group()


    def get_controller_ip(self) -> str:
        return self.module.network.controller_ip


    def get_recording_folder(self) -> str:
        return self.module.recording.recording_folder


    def get_to_export_folder(self) -> str:
        return self.module.export.to_export_folder


    def get_exported_folder(self) -> str:
        return self.module.export.exported_folder


    def summarize_recording_state(self, session_name: str = None) -> dict:
        return self.module.export.summarize_recording_state(session_name)


    def on_recording_stopped(self) -> None:
        hook = getattr(self.module, "on_recording_stopped", None)
        if hook is not None:
            hook()

    def get_recording_status(self) -> bool:
        return self.module.recording.is_recording


    def get_measured_recording_rate(self) -> float | None:
        """Bytes/second actually written to the recordings tree over this
        recording (None when not recording / before the sampler has two
        points). See Recording._sample_recording_bytes."""
        return getattr(self.module.recording, "_measured_rec_bytes_per_s", None)

    def get_audio_clip_pct(self) -> float | None:
        """Microphone only: rolling % of samples clipping on the loudest
        AudioMoth (from the monitoring stream). None for other module types
        or when no monitor data is live."""
        if not getattr(self.module, "monitor_data", None):
            return None
        return getattr(self.module, "_monitor_clip_pct", None)

    def get_frame_clock(self) -> dict | None:
        """Camera only: the fitted frame clock (CameraBase.
        frame_clock_status) for the live FrameSync check. None for other
        module types, cameras without it (basler), or no recent frames."""
        fn = getattr(self.module, "frame_clock_status", None)
        if fn is None:
            return None
        try:
            return fn()
        except Exception as e:  # never let it drop a heartbeat
            self.module.logger.debug(f"frame_clock_status failed: {e}")
            return None

    def get_frame_clip_pct(self) -> float | None:
        """Camera only: rolling % of the frame clipped white / crushed black
        (whichever is worse). None for non-camera modules or before the
        exposure sampler has run (see CameraBase._maybe_sample_exposure)."""
        if not getattr(self.module, "_exposure_sample_history", None):
            return None
        # Only a real problem counts: a clipped background with a well-
        # exposed subject reports 0 (exposure_check).
        verdict = getattr(self.module, "_exposure_verdict", None)
        if verdict == "over":
            return getattr(self.module, "_exposure_over_pct", 0.0)
        if verdict == "under":
            return getattr(self.module, "_exposure_under_pct", 0.0)
        if verdict is None:
            return max(getattr(self.module, "_exposure_over_pct", 0.0),
                       getattr(self.module, "_exposure_under_pct", 0.0))
        return 0.0

    def get_rfid_db_status(self) -> dict | None:
        """RFID only: local store + DB sync state; None for other types."""
        fn = getattr(self.module, "rfid_db_status", None)
        return fn() if callable(fn) else None

    def get_lighting_status(self) -> dict | None:
        """DMX lighting only: the lighting block; None for other types."""
        fn = getattr(self.module, "lighting_status", None)
        return fn() if callable(fn) else None

    def get_hardware_fault(self) -> str | None:
        """Human-readable reason a module's expected sensor/peripheral
        hardware is missing or failed to initialise, or None when healthy.
        Generic across module types via getattr -- any module can set
        self.hardware_fault (see CameraBase.__init__ for the reference
        implementation) without this facade method needing a per-type
        branch."""
        return getattr(self.module, "hardware_fault", None)


    def get_recording_session_id(self) -> str:
        return self.module.recording_session_id


    def get_staged_files(self) -> list:
        return self.module.export.staged_for_export


    def get_ptp_status(self) -> dict:
        return self.module.ptp.get_status()


    def get_ptp_recent_offset_range(self, window_s: float) -> dict:
        return self.module.ptp.get_recent_offset_range(window_s)


    def get_health(self) -> dict:
        return self.module.health.get_health()


    def get_segment_id(self) -> int:
        return self.module.recording.segment_id


    def get_segment_start_time(self) -> int:
        return self.module.recording.segment_start_time


    def get_utc_time(self, timestamp: int) -> str:
        return self.module.get_utc_time(timestamp)


    def get_utc_date(self, timestamp: int) -> str:
        return self.module.get_utc_date(timestamp)


    def get_filename_prefix(self) -> str:
        """Return the prefix for all recorded files - typically looks like <recording_folder>/<session_name>_<recording_session_id> e.g. rec/habitat_wistar21_C2_1"""
        return self.module.recording.current_filename_prefix


    def get_short_mac(self, interface: str = "eth0") -> str:
        """Return the last 4 hex characters of the MAC address on the given interface."""
        return self.module.get_mac_address(interface)[-4:]


    """Utility Methods"""
    def generate_session_id(self, module_id: str) -> str:
        return self.module.generate_session_id(module_id)


    def run_shell_cmd(self, cmd: list) -> tuple[bool, str]:
        try:
            result = subprocess.run(cmd, check=True, text=True, capture_output=True)
            self.logger.info(f"Command succeeded: {result.stdout}")
            return True, result.stdout
        except subprocess.CalledProcessError as e:
            self.logger.error(f"Command failed: {e.stderr}")
            return False, e.stderr


    """Communication Methods"""
    def send_status(self, status_data: dict[str, Any]) -> None:
        """Send a response to the controller"""
        self.module.communication.send_status(status_data)


    def handle_command(self, raw_command: str) -> None:
        """Handle an incoming command from the controller"""
        self.module.command.handle_command(raw_command)

    def notify_heartbeat_sent(self) -> None:
        """Notify the ack watchdog that a heartbeat was just sent."""
        self.module.communication.notify_heartbeat_sent()


    """Module Specific Recording Methods"""
    def pre_create_first_segment(self, start_at: float) -> None:
        """Called before the scheduled-start spin-wait to let the module
        pre-open the video container and CSV so start_encoder() is the
        only call at the precise moment."""
        fn = getattr(self.module, "_pre_create_first_segment", None)
        if callable(fn):
            fn(start_at)

    def start_new_recording(self) -> bool:
        """Implement module specific logic to start initial recording segment."""
        return self.module._start_new_recording()


    def start_next_recording_segment(self) -> bool:
        """Implement module specific logic to start next recording segment."""
        return self.module._start_next_recording_segment()


    def stop_recording(self) -> bool:
        """Implement module specific stop recording logic."""
        self.logger.info("Executing module specific stop recording functionality")
        return self.module._stop_recording()


    def check_recording_alive(self) -> tuple[bool, str | None]:
        """Ask the module-specific implementation whether the recording is
        still actually happening (e.g. a capture thread/process alive),
        not just that stop_recording() hasn't been called yet."""
        return self.module._check_recording_alive()


    """File Export"""
    def get_current_session_name(self) -> str:
        return self.module.recording.current_session_name


    def get_session_from_filename(self, filename: str) -> str:
        return self.module.export.session_from_filename(filename)


    def get_start_time_from_filename(self, filename: str) -> str:
        return self.module.recording.get_start_time_from_filename(filename)


    def export_staged(self, export_path: str):
        return self.module.export.export_staged(export_path)

    def signal_export_ready(self, export_path: str) -> None:
        """Notify the controller that files are staged and ready to export."""
        folder = self.module.export.to_export_folder
        names = os.listdir(folder)
        staged_bytes = 0
        for name in names:
            try:
                staged_bytes += os.path.getsize(os.path.join(folder, name))
            except OSError:
                pass
        self.send_status({
            "type": "export_ready",
            "export_path": export_path,
            "file_count": len(names),
            # Lets the controller size a module's export before it starts,
            # for the session page's overall progress and time estimate.
            "bytes_total": staged_bytes,
        })


    def stage_file_for_export(self, filename: str) -> None:
        """Stage a file for export when next segment starts or recording is stopped."""
        self.module.export.stage_file_for_export(filename)


    def add_session_file(self, filename: str) -> None:
        """Add a file to the recording session - mayb be redundant with stage_file_for_export"""
        self.module.export.add_session_file(filename)


    def _export_files(self, files: list):
        """Exports all files in the to_export list"""
        try:
            # Use the export manager's method for consistency
            if self.module.export.export_current_session_files(
                session_files=files,
                recording_folder=self.facade.get_recording_folder(),
                recording_session_id=self.facade.get_recording_session_id(),
                session_name=self.facade.get_current_session_name()
            ):
                self.logger.info("Auto-export completed successfully")

                if self.module.config.get("delete_on_export", True):
                    self.module._clear_recordings(filenames=files)
                    self.module._clear_exported_files_from_session_files()
                    self.module.recording.to_export = [] # empty the list of files to export
            else:
                self.logger.warning("Auto-export failed, but recording was successful")
        except Exception as e:
            self.logger.error(f"Auto-export error: {e}")


    """Event callbacks"""
    def on_module_config_change(self, updated_keys: list[str] | None) -> None:
        """When the module config changes, this is triggered"""
        self.module.on_module_config_change(updated_keys)


    def when_controller_discovered(self, controller_ip: str, controller_port: int) -> None:
        """When the Network object discovers a controller via mDNS/zeroconf, this gets triggered"""
        self.module.when_controller_discovered(controller_ip, controller_port)


    def controller_disconnected(self) -> None:
        self.module.controller_disconnected()


    def when_recording_starts(self):
        self.module.export.when_recording_starts()


    """Network"""
    def subscribe_to_topic(self, topic: str):
        """Subscribe to commands for supplied topic."""
        self.module.communication.subscribe_to_topic(topic)


    def unsubscribe_from_topic(self, topic: str):
        """Unsubscribe from commands related to given topic. Typically used when module changes group."""
        self.module.communication.unsubscribe_from_topic(topic)


