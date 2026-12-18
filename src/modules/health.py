#!/usr/bin/env python3
"""
Module Health Manager

This class is responsible for monitoring module system resources and reporting status to the controller.

Author: Andrew SG
Created: 16/05/2025
"""

import logging
import os
import threading
import time

import psutil

from src.shared.health import ModuleHealthSnapshot, decode_throttled
from src.shared.netlink import LinkStats
from src.shared.supervised import REGISTRY, supervise


class Health:
    """
    This class is responsible for monitoring module system resources and reporting status to the controller.
    """
    def __init__(self, config=None):
        self.logger = logging.getLogger(__name__)
        self.config = config
        # time.monotonic() is unaffected by PTP/NTP clock steps — using
        # time.time() here would make uptime appear inflated after PTP sync
        # steps the wall clock on first boot.
        self._start_monotonic = time.monotonic()

        # Heartbeat parameters
        self.heartbeat_interval = self.config.get("module.heartbeat_interval", 30)
        self.heartbeats_active = False
        self._heartbeat_stop = threading.Event()
        # eth0 link state + error counters for the System -> Network tab.
        self._link_stats = LinkStats("eth0")

    def start_heartbeats(self) -> bool:
        """Start sending periodic heartbeats to the controller

        Args:
            heartbeat_callback: Function that returns the heartbeat data to send
            interval: Time between heartbeats in seconds

        Returns:
            bool: True if heartbeats were started successfully
        """
        if self.heartbeats_active:
            self.logger.info("Heartbeats already active")
            return False

        if not self.facade.get_controller_ip():
            self.logger.error("Cannot start heartbeats: not connected to controller")
            return False

        self.heartbeats_active = True
        # Supervised (src/shared/supervised.py), fresh Event per start.
        self._heartbeat_stop = threading.Event()
        self.heartbeat_thread = supervise(
            "health.heartbeat", self._heartbeat_loop,
            stop_event=self._heartbeat_stop, logger=self.logger)
        return True

    def _heartbeat_loop(self, stop_event: threading.Event | None = None):
        """Loop sending heartbeats until stopped.

        An exception while building/sending one (a psutil or PTP read glitch
        in get_health(), say) used to set heartbeats_active = False and end
        heartbeats for good -- ~90 s later the controller marked a healthy,
        still-recording module offline. Now it propagates to the supervisor,
        which logs it and restarts the loop, so the next beat is only ~1 s
        late.
        """
        stop_event = stop_event or self._heartbeat_stop
        self.logger.info("Heartbeat thread started")
        last_heartbeat_time = 0
        check_interval = 0.1  # Check for stop flag every 100 ms

        while self.heartbeats_active and not stop_event.is_set():
            # Read by Module._watchdog_alive (systemd watchdog).
            self.heartbeat_progress_monotonic = time.monotonic()
            current_time = time.time()
            # Check if it's time to send a heartbeat
            if (current_time - last_heartbeat_time) >= int(self.heartbeat_interval):
                # Check if communication manager is still valid
                if not self.facade.get_controller_ip():
                    self.logger.warning(
                        "Controller IP not available, stopping heartbeats")
                    self.heartbeats_active = False
                    stop_event.set()  # deliberate stop, not a crash
                    break

                status = self.get_health()
                status['type'] = 'heartbeat'  # identifies a heartbeat status
                self.facade.send_status(status)
                self.facade.notify_heartbeat_sent()
                last_heartbeat_time = current_time

            # Short waits rather than the full interval, for a quick stop.
            stop_event.wait(check_interval)

    def get_health(self) -> dict:
        """Get health metrics for the module"""
        ptp_status = self.facade.get_ptp_status()
        # Full offset range since the last heartbeat, not just the single
        # instantaneous sample above -- see get_recent_offset_range's
        # docstring for why.
        ptp_range = self.facade.get_ptp_recent_offset_range(self.heartbeat_interval)
        mem = psutil.virtual_memory()
        disk = psutil.disk_usage('/')
        snapshot = ModuleHealthSnapshot(
            timestamp=time.time(),
            cpu_temp=self.get_cpu_temp(),
            cpu_usage=psutil.cpu_percent(),
            memory_usage=mem.percent,
            memory_total_gb=round(mem.total / (1024 ** 3), 1),
            uptime=time.monotonic() - self._start_monotonic,
            disk_space=disk.percent,
            disk_used_gb=round(disk.used / (1024 ** 3), 1),
            disk_total_gb=round(disk.total / (1024 ** 3), 1),
            ptp4l_offset_ns=ptp_status.get('ptp4l_offset_ns'),
            ptp4l_freq=ptp_status.get('ptp4l_freq'),
            phc2sys_offset_ns=ptp_status.get('phc2sys_offset_ns'),
            phc2sys_freq=ptp_status.get('phc2sys_freq'),
            ptp4l_offset_ns_min=ptp_range.get('ptp4l_offset_ns_min'),
            ptp4l_offset_ns_max=ptp_range.get('ptp4l_offset_ns_max'),
            phc2sys_offset_ns_min=ptp_range.get('phc2sys_offset_ns_min'),
            phc2sys_offset_ns_max=ptp_range.get('phc2sys_offset_ns_max'),
            throttled=self.get_throttled(),
            recording=self.facade.get_recording_status(),
            rec_bytes_per_s=self.facade.get_measured_recording_rate(),
            audio_clip_pct=self.facade.get_audio_clip_pct(),
            frame_clip_pct=self.facade.get_frame_clip_pct(),
            frame_clock=self.facade.get_frame_clock(),
            hardware_fault=self.facade.get_hardware_fault(),
            version=self.facade.get_saviour_version(),
            **self.facade.get_build_info(),
            supervised_threads=REGISTRY.snapshot(),
            rfid_db=self.facade.get_rfid_db_status(),
            lighting=self.facade.get_lighting_status(),
            link=self._read_link(),
        )
        return snapshot.to_dict()

    def _read_link(self) -> dict | None:
        try:
            return self._link_stats.sample()
        except Exception as e:  # never let a sysfs glitch drop a heartbeat
            self.logger.debug(f"link stats unavailable: {e}")
            return None

    def get_cpu_temp(self):
        """Get CPU temperature"""
        try:
            temp = os.popen("vcgencmd measure_temp").readline()
            return float(temp.replace("temp=","").replace("'C\n",""))
        except:  # noqa: E722 -- no reading is just None
            return None

    # Last-seen "now" throttle flags, so we log the transition into a
    # brown-out / thermal-throttle state once rather than every heartbeat.
    _last_throttle_now: frozenset = frozenset()

    def get_throttled(self):
        """Raw `vcgencmd get_throttled` bitmask as an int, or None.

        Logs a WARNING when a *currently-active* flag (under-voltage, freq
        cap, throttling, soft-temp-limit) appears or changes -- the usual
        root cause of a PoE-powered Pi 5 misbehaving then recovering, and
        something the existing cpu_temp reading alone can't tell you (a Pi
        under-fed by an un-configured PoE HAT throttles well before it looks
        hot)."""
        try:
            out = os.popen("vcgencmd get_throttled").readline().strip()
            # "throttled=0x50005"
            value = int(out.split("=", 1)[1], 16)
        except Exception:
            return None
        try:
            now = frozenset(decode_throttled(value)["now"])
            if now and now != self._last_throttle_now:
                self.logger.warning(
                    f"Pi throttle flags active: {', '.join(sorted(now))} "
                    f"(get_throttled={hex(value)}) -- check PoE power "
                    f"(PSU_MAX_CURRENT) and cooling")
            elif not now and self._last_throttle_now:
                self.logger.info("Pi throttle flags cleared")
            self._last_throttle_now = now
        except Exception:
            pass
        return value

    def stop_heartbeats(self):
        """Stop sending heartbeats"""
        self.heartbeats_active = False
        self._heartbeat_stop.set()
        self.logger.info("Heartbeat flag set to false")

        # Ensure the thread has stopped
        if hasattr(self, 'heartbeat_thread') and self.heartbeat_thread and self.heartbeat_thread.is_alive():
            self.logger.info("Waiting for heartbeat thread to stop...")
            self.heartbeat_thread.join(timeout=1.0)
            if self.heartbeat_thread.is_alive():
                self.logger.warning("Heartbeat thread did not stop cleanly - continuing shutdown")

        self.logger.info("Heartbeat thread stopped")

    def cleanup(self): # TODO: is this redundant with the stop_heartbeats method?
        """Clean up resources"""
        self.stop_heartbeats()

