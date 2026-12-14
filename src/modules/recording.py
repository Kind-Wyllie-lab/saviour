#!/usr/bin/env python3
"""
Module Recording Manager

This class is used to manage recording methods for the module - starting and stopping recordings, batch exporting for 24/7 recordings, updating files for export.

Sequence
- controller sends call to start_recording()
- name and duration (if any) are set as params
- the initial recording segment is created
- threads are started
-- self.health_recording_thread records health metadata to a csv for the current segment
-- self._recording_duration_thread is used to automatically stop recording after preset duration
-- self.monitor_recording_segments_thread is used to stop and start new recording segments when condition is met

Author: Andrew SG
Created: 12/01/2026
"""

import csv
import logging
import os
import shutil
import subprocess
import threading
import time

from src.modules.config import Config
from src.shared.service_unit import service_unit
from src.shared.supervised import supervise


def _journalctl(args: list, timeout: int = 20) -> str:
    """Run a journalctl query, returning stdout or a short error string.
    Never raises."""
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


def _parse_segment_minutes(value) -> int | None:
    """A start_recording segment_minutes: a positive whole number of minutes
    (int or numeric string), else None (use the config's)."""
    if value is None or isinstance(value, bool):
        return None
    try:
        mins = int(float(value))
    except (TypeError, ValueError):
        return None
    return mins if mins > 0 else None


def _parse_duration_s(duration) -> int | None:
    """Whole seconds from a duration given as int, float or numeric string;
    None for None, non-numeric or non-positive values."""
    if duration is None or isinstance(duration, bool):
        return None
    try:
        seconds = int(float(str(duration).strip()))
    except ValueError:
        return None
    return seconds if seconds > 0 else None


class Recording:
    def __init__(self, config: Config):
        # Basic Setup
        self.logger = logging.getLogger(__name__)
        self.config = config

        # Parameters from config
        self.recording_folder = f'{self.config.get("recording.recording_folder", "/var/lib/saviour/recordings")}/pending' # Location that files will be recorded to
        self.logger.info(f"Recording folder: {self.recording_folder}")
        os.makedirs(self.recording_folder, exist_ok=True)

        # State Flags
        self.is_recording = False

        # Main Recording Thread
        self._recording_duration_thread = None # A thread to automatically stop recording if a duration is given # TODO: Rename this something to do with auto stop recording
        self.recording_start_time = None # When a recording session was started
        self.recording_intended_start_at = None # The start_at timestamp requested by the controller (None = start immediately)
        # The session's protocol and its t = 0 (plans/session-protocol.md),
        # as sent with start_recording; None when the session has none. A
        # module type that runs protocols (TTL) reads them at start.
        self.session_protocol = None
        # Segment length for this recording from the controller (a habitat
        # plan's segment_minutes); None -> recording.segment_length_mins.
        self.segment_minutes_override: int | None = None
        self.session_protocol_start_at = None

        # Health metadata thread
        self.health_recording_thread = None # A thread to record health on
        self.health_stop_event = threading.Event() # An event to signal health recording thread to stop
        self.last_health_segment = None
        self.current_health_segment = None

        # Recording self-monitor thread — distinct from health metadata above
        # (which just logs whatever get_health() returns to a CSV): this asks
        # the module-specific implementation whether it's actually still
        # capturing data, and reports to the controller if not.
        self.recording_health_thread = None
        self.recording_health_stop_flag = threading.Event()
        self._health_was_unhealthy = False

        # Measured recording data rate — a reality check against the
        # config-derived estimate (src/shared/data_rate.py). Sampled from the
        # recordings tree by _sample_recording_bytes() on the health-monitor
        # tick; None while not recording / before the first two samples.
        self._measured_rec_bytes_per_s: float | None = None
        self._rec_byte_hwm: dict[str, int] = {}
        self._rec_bytes_baseline = 0
        self._rec_sample_start_ts: float | None = None

        # Tracking files for export
        self.current_filename_prefix = None
        # Set by _scheduled_start to avoid when_recording_starts() running twice
        self._recording_start_prepped = False

        # Segment based recording
        self.monitor_recording_segments_stop_flag = threading.Event()
        self.monitor_recording_segments_thread = None
        self.segment_id = 0
        self.segment_start_time = None
        self.segment_files = []

        # Local disk protection (roadmap A4). Set by a disk-critical auto-stop;
        # while set, start_recording() refuses until free space is back above
        # recording.local_warn_free_pct -- hysteresis, so a controller re-arm
        # can't restart recording onto a still-nearly-full disk and flap.
        self._disk_stopped = False


    """Start / Stop Recording"""
    def start_recording(self, session_name: str = None, duration: str = None,
                        start_at: float | None = None, protocol: dict | None = None,
                        protocol_start_at: float | None = None,
                        segment_minutes: int | None = None) -> dict:
        """Accept a start_recording command from the controller.

        If start_at is provided (a UTC epoch float), recording begins at that
        timestamp rather than immediately.  All modules share a PTP-disciplined
        clock so they all fire at the same wall-clock moment.

        protocol / protocol_start_at: the session's protocol and the session's
        t = 0 for it (the same on a re-arm, so steps stay on the session clock).
        segment_minutes: segment length for this recording (a habitat plan's),
        over recording.segment_length_mins; junk or <= 0 is ignored.
        """
        self.logger.info(
            f"start_recording called — session_name={session_name}, "
            f"duration={duration}, start_at={start_at}"
        )

        if self.is_recording:
            self.logger.info("Already recording")
            self.facade.send_status({"type": "recording_start_failed", "error": "Already recording"})
            return {"result": "error", "error": "Already recording"}

        blocked = self._disk_start_block_reason()
        if blocked:
            self.logger.error(f"Refusing to start recording: {blocked}")
            self.facade.send_status({
                "type": "recording_start_failed",
                "error": blocked,
                "reason": "disk_critical",
            })
            return {"result": "error", "error": blocked}

        self.recording_intended_start_at = start_at
        self.session_protocol = protocol if isinstance(protocol, dict) else None
        self.session_protocol_start_at = protocol_start_at
        self.segment_minutes_override = _parse_segment_minutes(segment_minutes)

        if start_at is not None:
            delay = start_at - time.time()
            if delay <= 0:
                self.logger.warning(
                    f"start_at is {-delay:.3f}s in the past (PTP drift?) — starting immediately"
                )
                return self._begin_recording(session_name, duration)
            self.logger.info(f"Recording scheduled to start in {delay:.3f}s")
            threading.Thread(
                target=self._scheduled_start,
                args=(session_name, duration, start_at),
                daemon=True,
                name="scheduled-recording-start",
            ).start()
            return {"result": "success"}

        return self._begin_recording(session_name, duration)


    def _scheduled_start(self, session_name: str, duration: str, start_at: float) -> None:
        """Pre-prepare, spin-wait to start_at, then begin recording.

        Three-stage approach to minimise inter-camera start jitter:
          1. Elevate this thread to SCHED_FIFO so the OS doesn't pre-empt it
             during the spin-wait (requires CAP_SYS_NICE / root).
          2. Pre-create the video container and CSV via the module hook so the
             only work left at start_at is start_encoder().
          3. Sleep until 10 ms before start_at then busy-spin so the wakeup
             jitter floor (~100–300 µs for time.sleep) is eliminated.
        """
        # 1. Real-time scheduling
        try:
            os.sched_setscheduler(0, os.SCHED_FIFO, os.sched_param(80))
            self.logger.info("Elevated to SCHED_FIFO priority 80 for scheduled start")
        except (PermissionError, AttributeError, OSError) as e:
            self.logger.debug(f"SCHED_FIFO unavailable ({e}); using normal scheduling")

        # This whole block runs in its own daemon thread, spawned by
        # start_recording() *after* it already returned {"result": "success"}
        # to the controller (command.py's own outer try/except has long since
        # returned by the time this runs, so it can't catch anything here) --
        # without this try/except, a failure anywhere below (e.g.
        # camera_base.py's _start_new_recording() hitting a busy encoder) had
        # no way to ever reach the controller at all, propagating only to
        # Python's default thread excepthook (stderr).
        try:
            # 2. Pre-compute session state so _get_video_filename() works
            #    correctly inside the module hook (current_filename_prefix
            #    would be None otherwise)
            self._pre_setup_session(session_name, start_at)

            # 3. Run when_recording_starts() BEFORE sleeping so that Samba I/O
            #    (config export, directory creation) is off the critical path.
            #    _begin_recording checks the flag and skips its own call.
            self.facade.when_recording_starts()
            self._recording_start_prepped = True

            # 4. Pre-create file handles before sleeping
            try:
                self.facade.pre_create_first_segment(start_at)
            except Exception as e:
                self.logger.warning(
                    f"pre_create_first_segment failed ({e}); "
                    "will open files at start time"
                )

            # 5. Sleep then spin
            delay = start_at - time.time()
            if delay > 0.010:
                time.sleep(delay - 0.010)
            while time.time() < start_at:
                pass

            self._begin_recording(session_name, duration)
        except Exception as e:
            self.logger.exception(f"Scheduled recording start failed: {e}")
            self.facade.send_status({"type": "recording_start_failed", "error": str(e)})


    def _pre_setup_session(self, session_name: str, start_at: float) -> None:
        """Set the string fields that _get_video_filename() needs before
        _begin_recording has run.

        Only sets in-memory string state — deliberately does NOT call
        when_recording_starts() (which has I/O side effects and already runs
        inside _begin_recording). _begin_recording will overwrite these with
        the same values, so calling this early is safe and idempotent.
        """
        self.current_session_name = self._format_session_name(session_name)
        module_name = self.facade.get_module_name()
        short_mac   = self.facade.get_short_mac()
        self.recording_session_id = (
            module_name if short_mac in module_name
            else f"{module_name}_{short_mac}"
        )
        if session_name:
            self.current_filename_prefix = (
                f"{self.recording_folder}/"
                f"{self.current_session_name}_{self.recording_session_id}"
            )
        else:
            self.current_filename_prefix = (
                f"{self.recording_folder}/{self.recording_session_id}"
            )
        os.makedirs(self.recording_folder, exist_ok=True)
        # Seed segment state so _get_video_filename() produces the correct name
        self.segment_id = 0
        self.segment_start_time = start_at


    def _begin_recording(self, session_name: str, duration: str) -> dict:
        """Immediately start recording. Called directly or from _scheduled_start."""
        # Store experiment folder information for export
        self.current_session_name = self._format_session_name(session_name)

        # For scheduled starts, when_recording_starts() was already called in
        # _scheduled_start (before the sleep, off the critical path).
        if not self._recording_start_prepped:
            self.facade.when_recording_starts()
        self._recording_start_prepped = False

        # Set up recording - filename and folder
        module_name = self.facade.get_module_name()
        short_mac = self.facade.get_short_mac()
        # Append MAC only when the name is custom (default module IDs already embed the MAC)
        self.recording_session_id = module_name if short_mac in module_name else f"{module_name}_{short_mac}"

        if session_name:
            self.current_filename_prefix = f"{self.recording_folder}/{self.current_session_name}_{self.recording_session_id}"
        else:
            self.current_filename_prefix = f"{self.recording_folder}/{self.recording_session_id}"

        self.logger.info(f"Filenames will be prefixed {self.current_filename_prefix}")
        os.makedirs(self.recording_folder, exist_ok=True)

        self.recording_start_time = time.time()
        self._reset_byte_sampler()

        # The legacy string path ("start_recording duration=60") delivers a
        # str; JSON may give int/float/None. A thread from an earlier timed
        # recording must not be start()ed again (RuntimeError).
        self._recording_duration_thread = None
        seconds = _parse_duration_s(duration)
        if duration is not None and seconds is None:
            self.logger.warning(f"Ignoring unusable duration {duration!r}")
        if seconds:
            self._recording_duration_thread = threading.Thread(
                target=self._auto_stop_recording, args=(seconds,), daemon=True
            )

        if not self._create_initial_recording_segment():
            # Module explicitly reported it could not start (e.g. missing
            # hardware) and is responsible for its own recording_start_failed
            # status -- see e.g. CameraBase._start_new_recording. Stop here
            # rather than falling through to the is_recording=True /
            # "recording_started" success below.
            self.logger.error(
                "Module could not start recording -- not marking session as recording"
            )
            return {
                "result": "error",
                "error": "Module could not start recording "
                         "(see recording_start_failed status)",
            }

        self._start_recording_segment_monitoring()
        self._start_new_health_recording()
        self._start_recording_health_monitoring()

        if self._recording_duration_thread:
            self._recording_duration_thread.start()

        self.is_recording = True

        self.logger.info("Sending recording started message to controller")
        self.facade.send_status({
            "type": "recording_started",
            "status": "success",
            "recording": True,
        })

        return {"result": "success"}


    def stop_recording(self, reason: str = "operator", detail: str | None = None,
                       extra: dict | None = None) -> bool:
        """Stop recording. Returns True if stopped, False otherwise.

        `reason` rides the recording_stopped status so the controller can tell
        an operator stop ("operator", the default for the remote command) from
        a module protecting itself (e.g. "disk_critical"), which it treats as
        a fault rather than a clean stop. `detail` / `extra` add a human
        message and structured fields (free_pct, resume_free_pct, ...).
        """
        self.logger.info(f"Stop recording called. to_export contains: {self.facade.get_staged_files()}")
        try:
            # Check if recording
            if not self.is_recording:
                self.logger.info("Already stopped recording")
                self.facade.send_status({
                    "type": "recording_stop_failed",
                    "error": "Not recording"
                })
                return False

            # Stop monitoring recording segment length
            self._stop_recording_segment_monitoring()
            self._stop_recording_health_monitoring()

            # Stop recording in general
            if not self.facade.stop_recording(): # Module specific implementation of stop_recording
                self.logger.warning("Something went wrong stopping recording.")
                self.facade.send_status({
                    "type": "recording_stopped",
                    "status": "error",
                })
                return {"result": "error", "error": "Failed to stop recording"}

            # Stop recording health metadata
            self._stop_recording_health_metadata()
            self.facade.stage_file_for_export(self.current_health_segment)
            self.logger.info("Made it past stop_recording_health_metadata call")

            # Snapshot this session's journal alongside the recording, so a
            # reboot/hang during a weeks-long unattended run is still
            # diagnosable once the volatile journal has rotated away and
            # nobody SSH'd in at the time.
            self._export_session_journal()

            stopped = {
                "type": "recording_stopped",
                "status": "success",
                "recording": False,
                "reason": reason,
            }
            if detail:
                stopped["detail"] = detail
            stopped.update(extra or {})
            self.facade.send_status(stopped)

            self.is_recording = False
            self._measured_rec_bytes_per_s = None
            self.logger.info("Made it past stop_recording call")
            # e.g. a camera applies config restarts it deferred while recording
            self.facade.on_recording_stopped()

            self.logger.info(f"Config says {self.config.get('export.auto_export')}")
            if self.config.get("export.auto_export") == True:
                export_path = f"{self.current_session_name}/{self.facade.get_utc_date(time.time())}/{self.facade.get_module_name()}"
                self.facade.signal_export_ready(export_path)

            return {"result": "Success"}

        except Exception as e:
            self.logger.exception(f"Error in stop_recording: {e}")
            return {"result": "failure", "message": f"Error in stop_recording: {e}"}


    def _export_session_journal(self) -> None:
        """Write this session's journal (saviour.service + kernel, since the
        recording started) into to_export/ so it rides the normal export to
        the share alongside the footage. Best-effort: never raise out of a
        stop. Toggle with recording.export_session_journal (default on)."""
        if not self.config.get("recording.export_session_journal", True):
            return
        try:
            since = self.recording_start_time or (time.time() - 86400)
            since_arg = f"@{int(since)}"
            sid = getattr(self, "recording_session_id", "module")
            prefix = getattr(self, "current_filename_prefix", None) \
                or f"{self.recording_folder}/{sid}"
            strtime = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
            path = f"{prefix}_journal_({strtime}).txt"
            body = "\n".join([
                f"=== journalctl --since {since_arg} -u {service_unit()} ===",
                _journalctl(["--since", since_arg, "-u", service_unit(),
                             "-n", "20000", "--output=short-precise"]),
                "",
                f"=== journalctl --since {since_arg} -k ===",
                _journalctl(["--since", since_arg, "-k", "-n", "20000"]),
                "",
            ])
            with open(path, "w") as f:
                f.write(body)
            self.facade.stage_file_for_export(path)
            self.logger.info(
                f"Staged session journal {os.path.basename(path)} for export")
        except Exception as e:
            self.logger.warning(f"Could not export session journal: {e}")


    def _format_session_name(self, session_name:str ) -> str:
        """
        Take an experiment name received from the frontend and put it in a file-safe format.
        """
        if not session_name:
            return ""
        formatted_session_name = "".join(c for c in session_name if c.isalnum() or c in (' ', '-', '_')).rstrip() # Keep alphanumeric characters and spaces, dashes, underscores
        formatted_session_name = formatted_session_name.replace(' ', '_') # Replace all spaces with underscores
        return formatted_session_name


    """Creating Recording Segments"""
    def _create_new_recording_segment(self):
        """Create new recording segment"""
        # Increment segment
        self.segment_id += 1
        self.segment_start_time = time.time()

        # Start new health metadata segment
        self._start_next_health_metadata_segment()

        # Start new actual recording segment
        self.facade.start_next_recording_segment() # Callback to tell specific module to start a new recording segment
        export_path = f"{self.current_session_name}/{self.facade.get_utc_date(time.time())}/{self.facade.get_module_name()}"
        self.facade.signal_export_ready(export_path) # Signal to controller that files are ready to export


    def _create_initial_recording_segment(self) -> bool:
        self.logger.info("Creating initial recording segment")
        self.segment_id = 0
        self.segment_start_time = time.time()
        self.logger.info(f"Segment {self.segment_id} started at {self.segment_start_time}")

        # Start video. Gated on `is False` specifically, not just falsy --
        # most module types' _start_new_recording() still return None (or
        # nothing at all) on success rather than explicit True, so treating
        # any falsy return as failure would incorrectly block them. Only a
        # literal False -- the explicit "I could not start" contract e.g.
        # CameraBase and apa_arduino already use -- is treated as failure.
        result = self.facade.start_new_recording()
        return result is not False


    def _segment_length_s(self) -> float:
        """This recording's segment length: the controller's segment_minutes
        if it sent one, else recording.segment_length_mins."""
        mins = self.segment_minutes_override
        if mins is None:
            mins = self.config.get("recording.segment_length_mins", 30)
        return float(mins) * 60

    """Segment Length Monitoring"""
    def _monitor_recording_length(self, stop_event: threading.Event | None = None):
        """
        Runs in a supervised thread (src/shared/supervised.py) and monitors
        length of current recording. If it exceeds segment length limit, stops
        and starts a new recording. An unexpected exception propagates to the
        supervisor, which logs it and restarts this loop.
        """
        stop_event = stop_event or self.monitor_recording_segments_stop_flag
        segment_length = self._segment_length_s()
        self.logger.info(f"Segment started at {self.segment_start_time},  segment length {segment_length}")

        recording_folder = self.config.get("recording._recording_folder", "/var/lib/saviour/recordings")
        to_export_folder = f"{recording_folder}/to_export"
        min_free_pct     = self.config.get("recording.local_min_free_pct", 10)
        warn_free_pct    = self.config.get("recording.local_warn_free_pct", 15)
        # Disk is checked on its own cadence, not only at segment rotation:
        # with 60-min segments a disk can fill mid-segment.
        disk_check_interval = self.config.get("recording._disk_check_interval_secs", 30)
        last_disk_check     = 0.0
        disk_warned         = False
        # Re-signal export_ready every 5 minutes while files are waiting,
        # so a controller restart or dropped ZMQ message doesn't silently block exports.
        export_signal_interval = 300
        last_export_signal     = 0.0

        while not stop_event.is_set():
            now = time.time()
            segment_due = now - self.segment_start_time > segment_length

            if segment_due or now - last_disk_check >= disk_check_interval:
                last_disk_check = now
                try:
                    free_pct, free_mb = self._local_disk_free()
                except OSError as e:
                    self.logger.warning(f"Could not check local disk space: {e}")
                else:
                    if free_pct < min_free_pct:
                        self._disk_critical_stop(
                            free_pct, free_mb, min_free_pct, warn_free_pct)
                        return
                    low = free_pct < warn_free_pct
                    if low != disk_warned:
                        disk_warned = low
                        self._send_disk_warning(low, free_pct, free_mb, min_free_pct)

            if segment_due:
                self._create_new_recording_segment()
                last_export_signal = now
                self.logger.info(f"Segment duration elapsed - new segment {self.segment_id} started at {self.segment_start_time}")

            # Periodically re-signal the controller if files are still waiting.
            elif (now - last_export_signal > export_signal_interval
                    and self.current_session_name):
                try:
                    waiting = [
                        f for f in os.listdir(to_export_folder)
                        if not f.startswith("PENDING_")
                    ]
                    if waiting:
                        export_path = (
                            f"{self.current_session_name}"
                            f"/{self.facade.get_utc_date(now)}"
                            f"/{self.facade.get_module_name()}"
                        )
                        self.logger.info(
                            f"{len(waiting)} file(s) still in to_export — re-signalling export_ready"
                        )
                        self.facade.signal_export_ready(export_path)
                        last_export_signal = now
                except OSError as e:
                    self.logger.warning(f"Export re-signal check failed: {e}")
                    # Back off to the normal interval; without this a missing
                    # to_export/ retried (and logged) ten times a second.
                    last_export_signal = now

            stop_event.wait(0.1)  # Avoid busy waiting


    # ----- Local disk protection (roadmap A4) --------------------------------

    def _local_disk_free(self) -> tuple[float, float]:
        """(free %, free MB) of the filesystem holding the recordings folder."""
        folder = self.config.get(
            "recording._recording_folder", "/var/lib/saviour/recordings")
        usage = shutil.disk_usage(folder)
        return usage.free / usage.total * 100, usage.free / 1_048_576

    def _disk_start_block_reason(self) -> str | None:
        """Why a start must be refused for disk space, or None if it may go.

        Below local_min_free_pct always blocks. After a disk-critical
        auto-stop, blocks until free space is back above local_warn_free_pct
        (hysteresis). An unreadable disk never blocks -- same as before.
        """
        min_pct = self.config.get("recording.local_min_free_pct", 10)
        warn_pct = self.config.get("recording.local_warn_free_pct", 15)
        try:
            free_pct, free_mb = self._local_disk_free()
        except Exception as e:
            self.logger.warning(f"Could not check local disk space before start: {e}")
            return None
        if free_pct < min_pct:
            return (f"Local disk critically low ({free_pct:.1f}% free, "
                    f"{free_mb:.0f} MB; minimum {min_pct}%)")
        if self._disk_stopped:
            if free_pct < warn_pct:
                return (f"Stopped earlier for low disk; waiting for {warn_pct}% free "
                        f"before recording again ({free_pct:.1f}% now)")
            self.logger.info(
                f"Local disk back to {free_pct:.1f}% free — recording allowed again")
            self._disk_stopped = False
        return None

    def _disk_critical_stop(self, free_pct: float, free_mb: float,
                            min_pct: float, warn_pct: float) -> None:
        detail = (f"Local disk critically low ({free_pct:.1f}% free, "
                  f"{free_mb:.0f} MB; minimum {min_pct}%)")
        self.logger.error(
            f"{detail} — stopping recording to protect the filesystem. Recording "
            f"can resume once exports free space back above {warn_pct}%."
        )
        self._disk_stopped = True
        self.stop_recording(
            reason="disk_critical",
            detail=detail,
            extra={
                "free_pct": round(free_pct, 1),
                "free_mb": round(free_mb),
                "resume_free_pct": warn_pct,
            },
        )

    def _send_disk_warning(self, low: bool, free_pct: float, free_mb: float,
                           min_pct: float) -> None:
        """Early heads-up on the recording_health_warning channel while
        there's still time to free space, before the hard stop."""
        if low:
            message = (f"Local disk low: {free_pct:.1f}% free ({free_mb:.0f} MB) — "
                       f"recording stops at {min_pct}%")
            self.logger.warning(message)
            self.facade.send_status({
                "type": "recording_health_warning",
                "status": "unhealthy",
                "source": "disk",
                "message": message,
            })
        else:
            self.logger.info(f"Local disk recovered to {free_pct:.1f}% free")
            self.facade.send_status({
                "type": "recording_health_warning",
                "status": "recovered",
                "source": "disk",
            })

    def _start_recording_segment_monitoring(self):
        # A fresh Event per recording, not clear() on the old one: if the last
        # recording's join timed out, clearing its event would revive that
        # loop and leave two monitors running.
        self.monitor_recording_segments_stop_flag = threading.Event()
        self.segment_start_time = self.recording_start_time
        self.segment_id = 0
        self.monitor_recording_segments_thread = supervise(
            "recording.segment_monitor", self._monitor_recording_length,
            stop_event=self.monitor_recording_segments_stop_flag, logger=self.logger)


    def _stop_recording_segment_monitoring(self):
        self.logger.info("Stopping recording segment monitoring.")
        try:
            self.monitor_recording_segments_stop_flag.set()
            # The disk auto-stop calls stop_recording() from *this* thread;
            # joining yourself raises RuntimeError. It returns right after.
            if self.monitor_recording_segments_thread is not threading.current_thread():
                self.monitor_recording_segments_thread.join(timeout=5)
            return True
        except Exception as e:
            self.logger.error(f"Error stopping recording segment monitoring thread: {e}")
            return False


    """Recording self-monitoring"""
    def _monitor_recording_health(self, stop_event: threading.Event | None = None):
        """
        Runs in a thread for the whole recording (not per-segment, unlike
        the health-metadata thread). Periodically asks the module-specific
        implementation whether it's still actually capturing data -- e.g. a
        dead AudioMoth thread or a camera pipeline that's gone silent --
        which _monitor_recording_length never checks: that thread only
        tracks segment-rotation timing and disk space.

        Requires `strikes` consecutive failed checks before reporting, to
        absorb brief timing races rather than false-alarm on them -- e.g.
        the short window during segment rotation where a module's capture
        threads are legitimately down while old ones are joined and new
        ones started.

        Supervised (src/shared/supervised.py): an exception from the
        module's check_recording_alive() is no longer swallowed every tick --
        it propagates, is logged once with a traceback, the loop restarts,
        and a repeat shows up as a crash-looping thread in module health.
        The unhealthy flag lives on self so a restart can't lose a pending
        "recovered".
        """
        stop_event = stop_event or self.recording_health_stop_flag
        interval = self.config.get("recording._health_check_interval_secs", 10)
        strikes_threshold = self.config.get("recording._health_check_strikes", 2)
        strikes = 0

        while not stop_event.wait(timeout=interval):
            # The data-rate sampler is auxiliary telemetry; it must never take
            # the liveness check down with it.
            try:
                self._sample_recording_bytes()
            except Exception as e:
                self.logger.debug(f"Recording byte sampler failed: {e}")

            alive, detail = self.facade.check_recording_alive()

            if not alive:
                strikes += 1
                self.logger.warning(
                    f"Recording health check failed ({strikes}/{strikes_threshold}): {detail}"
                )
                if strikes >= strikes_threshold and not self._health_was_unhealthy:
                    self._health_was_unhealthy = True
                    self.facade.send_status({
                        "type": "recording_health_warning",
                        "status": "unhealthy",
                        "message": detail or "Recording health check failed",
                    })
            else:
                if self._health_was_unhealthy:
                    self.logger.info("Recording health check recovered")
                    self.facade.send_status({
                        "type": "recording_health_warning",
                        "status": "recovered",
                    })
                strikes = 0
                self._health_was_unhealthy = False


    # ----- Measured recording data rate --------------------------------------

    def _reset_byte_sampler(self) -> None:
        self._measured_rec_bytes_per_s = None
        self._rec_byte_hwm = {}
        self._rec_bytes_baseline = 0
        self._rec_sample_start_ts = None

    def _sample_recording_bytes(self) -> None:
        """Walk the recordings tree (pending/ + to_export/) and keep a
        per-file high-water-mark of size, so the cumulative total is
        monotonic even after export removes a file. The average rate since
        the first sample is a reality check against the config estimate.

        First call establishes the baseline (returns None); the rate is
        available from the second call on."""
        if not self.is_recording:
            return
        root = os.path.dirname(self.recording_folder)  # .../recordings
        seen_any = False
        for dirpath, _dirs, files in os.walk(root):
            for name in files:
                seen_any = True
                try:
                    sz = os.path.getsize(os.path.join(dirpath, name))
                except OSError:
                    continue
                # A file mid-export is briefly renamed PENDING_<name>; strip
                # it so the same file isn't tracked under two keys.
                key = name[8:] if name.startswith("PENDING_") else name
                if sz > self._rec_byte_hwm.get(key, 0):
                    self._rec_byte_hwm[key] = sz
        if not seen_any:
            return

        now = time.time()
        cum = sum(self._rec_byte_hwm.values())
        if self._rec_sample_start_ts is None:
            self._rec_sample_start_ts = now
            self._rec_bytes_baseline = cum
            return
        elapsed = now - self._rec_sample_start_ts
        if elapsed >= 1:
            self._measured_rec_bytes_per_s = max(
                0.0, (cum - self._rec_bytes_baseline) / elapsed)

    def _start_recording_health_monitoring(self):
        self.recording_health_stop_flag = threading.Event()  # fresh, see above
        self._health_was_unhealthy = False
        self.recording_health_thread = supervise(
            "recording.health_monitor", self._monitor_recording_health,
            stop_event=self.recording_health_stop_flag, logger=self.logger)


    def _stop_recording_health_monitoring(self):
        self.logger.info("Stopping recording health monitoring.")
        try:
            self.recording_health_stop_flag.set()
            if self.recording_health_thread:
                self.recording_health_thread.join(timeout=5)
            return True
        except Exception as e:
            self.logger.error(f"Error stopping recording health monitoring thread: {e}")
            return False


    """Auto stop after duration"""
    def _auto_stop_recording(self, duration: int):
        self.logger.info(f"Starting thread to stop recording after {duration}s")
        while ((time.time() - self.recording_start_time) < duration):
            remaining_time = duration - (time.time() - self.recording_start_time)
            self.logger.info(f"Still recording, {remaining_time}s left")
            time.sleep(0.5) # Wait
        self.logger.info("Stopping recording")
        self.stop_recording()


    """Methods to record health metadata"""
    def _start_health_metadata_thread(self) -> None:
        """Start a thread to record health metadata segment. Will continue until stopped."""
        # Set up thread
        self.health_stop_event.clear() # Clear the stop flag before starting
        self.health_recording_thread = threading.Thread(target=self._record_health_metadata, daemon=True)
        self.health_recording_thread.start()
        if not self.health_recording_thread:
            self.logger.error("Failed to start health recording thread")
        else:
            self.logger.info("Health recording thread started")


    def _start_new_health_recording(self) -> None:
        """Start the initial health recording segment"""
        # Set up filename for initial segment
        csv_filename = self._get_health_segment_filename()
        self.current_health_segment = csv_filename

        # Start the thread
        self._start_health_metadata_thread()


    def _start_next_health_metadata_segment(self) -> None:
        """Start thread to record next health metadata segment."""
        # Stop recording health metadata
        self._stop_recording_health_metadata()

        # Get new filename and stage last file for export
        self.last_health_segment = self.current_health_segment
        self.current_health_segment = self._get_health_segment_filename()
        self.facade.stage_file_for_export(self.last_health_segment)

        # Start new thread
        self._start_health_metadata_thread()


    def _get_health_segment_filename(self) -> str:
        """Return a filename for the current health metadata segment"""
        strtime = self.facade.get_utc_time(self.segment_start_time)
        return f"{self.current_filename_prefix}_health_metadata_({self.segment_id}_{strtime}).csv"


    def _stop_recording_health_metadata(self) -> None:
        """Stop an existing health_recording_thread"""
        self.logger.info("Inside stop_recording_health_metadata call")
        if self.health_recording_thread and self.health_recording_thread.is_alive():
            self.logger.info("Signalling health recording thread to stop")
            self.health_stop_event.set()
            self.health_recording_thread.join(timeout=5)
            if self.health_recording_thread.is_alive():
                self.logger.warning("Health recording thread did not terminate cleanly")
            else:
                self.logger.info("Health recording thread stopped")
        else:
            self.logger.warning("No active health recording thread was found to stop")


    def _record_health_metadata(self):
        """Retrieve health metadata and write to csv tile"""
        interval = self.config.get("health_metadata_recording_interval", 1)
        csv_filename = self.current_health_segment
        # Nested dicts for heartbeats, not CSV columns (lighting has its own
        # per-session lighting CSV).
        omit = {"supervised_threads", "lighting"}
        fieldnames = [k for k in self.facade.get_health() if k not in omit]
        with open(csv_filename, "a", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
            writer.writeheader()
            while not self.health_stop_event.is_set():
                data = self.facade.get_health()
                writer.writerow(data)
                f.flush() # Ensure each line is written
                # Wait for either a stop signal or timeout
                if self.health_stop_event.wait(timeout=interval): # "Sleeps" for duration of interval if it shouldn't exit
                    break


    """File handling"""
    def get_start_time_from_filename(self, filename: str) -> str:
        import re
        # Extract "YYYYMMDD-HHMMSS" from the "(segment_YYYYMMDD-HHMMSS)" pattern.
        # Handles filenames that have suffixes after the datetime (e.g. _timestamps.csv).
        m = re.search(r'\((\d+)_(\d{8}-\d{6})\)', filename)
        if m:
            return m.group(2)
        # Fallback: old behaviour (works for bare .ts files)
        return filename.rsplit("_", maxsplit=1)[-1][0:-1]
