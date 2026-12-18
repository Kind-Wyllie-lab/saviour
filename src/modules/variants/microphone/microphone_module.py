#!/usr/bin/env python3
"""
SAVIOUR System - Audiomoth Module Class

This class extends the base Module class to handle audiomoth-specific functionality.

Author: Andrew SG / Domagoj Anticic
Created: 18/08/2025

Parts of code based on https://github.com/Kind-Wyllie-lab/audiomoth_multimicrophone_setup by Domagoj Anticic
"""

import collections
import json
import math
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time

import cv2
import numpy as np
import soundcard
import soundfile

AUDIOMOTH_CMD = "/usr/local/bin/AudioMoth-USB-Microphone"

# Import SAVIOUR dependencies
sys.path.append(os.path.dirname(os.path.dirname(os.path.dirname(__file__))))
from modules import boot_config
from modules.mjpeg_stream import MJPEGStreamServer
from modules.module import Module, check, command
from modules.sync_pulser import SyncPulser, find_pio_pwm
from src.shared import spectrogram_palette as palette


class AudiomothModule(Module):
    def __init__(self, module_type="microphone"):
        # Call the parent class constructor
        super().__init__(module_type)

        # Initialize audiomoth
        self.mics = [] # An empty list for discovering all connected mics
        self.audiomoths = {} # An empty dict for discovering connected audiomoths
        # None once at least one AudioMoth is confirmed connected; otherwise a
        # human-readable reason. Kept fresh by _check_audiomoths() (re-scans
        # live, since AudioMoths are hot-pluggable unlike a camera sensor) and
        # surfaced the same way as CameraBase.hardware_fault -- readiness
        # check + every health heartbeat.
        self.hardware_fault: str | None = None
        # serial -> {"external": bool, "active": "internal"|"external"} from
        # the AudioMoth tool's MICROPHONE query (_refresh_inputs).
        self.audiomoth_inputs: dict[str, dict] = {}
        self._inputs_for: frozenset = frozenset()
        self._inputs_checked_at = 0.0
        self._input_watch_stop = threading.Event()
        self._find_audiomoths() # Discover any and all connected microphones

        # Per-segment recording threads and state
        self.audiomoth_threads = []
        self.current_recording_files = {}  # serial -> current filename
        # Each segment's threads get their own stop Event (passed in, never
        # reused or clear()ed): a rotation sets the old segment's Event, then
        # creates a fresh one for the new threads. _recording_stop_event stops
        # every thread at session end.
        self._segment_stop_event = threading.Event()
        self._recording_stop_event = threading.Event()

        # State flags
        self.is_recording = False
        self.latest_recording = None
        self.recording_start_time = None

        # Monitoring stream state
        self.monitor_stream = MJPEGStreamServer(
            render_fn=self._next_monitor_frame,
            render_key_fn=self._render_tile,
            interval=0.1,
            logger=self.logger,
            name="Audiomoth",
        )
        self.should_stop_monitoring_stream = False
        self.monitor_threads = []
        # {serial: {'level_db': float, 'peak_db': float, 'spectrum_db': ndarray, 'freqs': ndarray}}
        self.monitor_data = {}
        self.monitor_data_lock = threading.Lock()
        self.peak_hold_data = {}  # {serial: {'value_db': float, 'time': float}}

        # --- Clipping indicator (data-quality warning, coarse, setup-time) ---
        # A too-high AudioMoth gain saturates loud USVs -- exactly the events
        # you're recording for -- and it's invisible until you open the files.
        # The monitor thread tracks a rolling clipped-sample fraction per
        # AudioMoth; _record_microphone_segment counts clipped samples into
        # each segment's timestamp sidecar. Warning only, never gates.
        # serial -> deque of per-block clipped fractions
        self._clip_frac_history: dict = {}
        # max rolling % across AudioMoths, for the health snapshot
        self._monitor_clip_pct = 0.0
        # accumulated across the current recording
        self._session_clipped_samples = 0
        self._session_total_samples = 0

        # A/V sync test rig (buzzer/LED on this Pi's GPIO, docs/AV_SYNC_TEST.md)
        self._sync_pulser: SyncPulser | None = None
        self._sync_lock = threading.Lock()      # one pulse train at a time
        self._sync_pulses_csv: str | None = None  # this recording's edge log
        self.last_sync_selftest: dict | None = None

        # Update config
        self.config.load_module_config("microphone_config.json")

        # Set up audiomoth-specific callbacks for the command handler
        self.audiomoth_commands = {
            'monitor': self.monitor,
            'list_audiomoths': self.list_audiomoths,
            'configure_audiomoth': self.configure_audiomoth,
            'update_gain': self.update_gain,
        }
        self.command.set_commands(self.audiomoth_commands)


    @command()
    def configure_audiomoth(self):
        """Configure all connected AudioMoths from current audiomoth config. Interrupts the stream briefly."""
        sample_rate = int(self.config.get("audiomoth.sample_rate", 192000))
        gain        = int(self.config.get("audiomoth.gain", 2))
        filter_type = self.config.get("audiomoth.filter_type", "none")
        filter_lo   = int(self.config.get("audiomoth.filter_lo_hz", 20000))
        filter_hi   = int(self.config.get("audiomoth.filter_hi_hz", 90000))

        cmd = [AUDIOMOTH_CMD, "config", str(sample_rate), "gain", str(gain)]

        if filter_type == "lpf":
            cmd += ["lpf", str(filter_hi)]
        elif filter_type == "hpf":
            cmd += ["hpf", str(filter_lo)]
        elif filter_type == "bpf":
            cmd += ["bpf", str(filter_lo), str(filter_hi)]

        # CLI flag names: lgr / esm / d48  (not low/energy/no48)
        if self.config.get("audiomoth.low_gain_range", False):
            cmd.append("lgr")
        if self.config.get("audiomoth.energy_saver_mode", False):
            cmd.append("esm")
        if self.config.get("audiomoth.disable_48hz_filter", False):
            cmd.append("d48")

        def _run(c):
            r = subprocess.run(c, capture_output=True, text=True, timeout=10)
            self._audiomoth_quiet_after = time.monotonic() + self._AFTER_UPDATE_S
            # The binary writes errors to stdout (puts()), not stderr
            msg = (r.stdout.strip() or r.stderr.strip())
            return r.returncode, msg

        try:
            rc, msg = _run(cmd)
            if rc != 0:
                self.logger.error(f"AudioMoth config failed: {msg}")
                return {"result": "Error", "error": msg}
            self.logger.info(f"AudioMoth configured: {' '.join(cmd)}")
            override_errors = self._apply_gain_overrides()
            self._apply_inputs()

            # LED is a separate top-level operation, not a config flag
            led_enabled = self.config.get("audiomoth.led_enabled", True)
            led_rc, led_msg = _run([AUDIOMOTH_CMD, "led", "true" if led_enabled else "false"])
            if led_rc != 0:
                self.logger.warning(f"AudioMoth LED set failed: {led_msg}")

            if override_errors:
                return {"result": "Error", "output": msg,
                        "error": "; ".join(override_errors)}
            return {"result": "Success", "output": msg}
        except FileNotFoundError:
            self.logger.error(f"AudioMoth binary not found at {AUDIOMOTH_CMD}")
            return {"result": "Error", "error": "Binary not found — run setup.sh to install"}
        except subprocess.TimeoutExpired:
            return {"result": "Error", "error": "Command timed out"}
        except Exception as e:
            return {"result": "Error", "error": str(e)}


    # -- Per-AudioMoth gain (audiomoth_settings) ---------------------------

    def _gain_overrides(self) -> dict[str, int]:
        """serial -> gain for every AudioMoth with a valid per-device gain in
        `audiomoth_settings`. Invalid entries are logged and skipped, so one
        bad value can't stop the rest being applied."""
        raw = self.config.get("audiomoth_settings", {}) or {}
        out: dict[str, int] = {}
        if not isinstance(raw, dict):
            return out
        for serial, settings in raw.items():
            if not isinstance(settings, dict) or settings.get("gain") in (None, ""):
                continue
            try:
                gain = int(settings["gain"])
            except (TypeError, ValueError):
                gain = -1
            if 0 <= gain <= 4:
                out[serial] = gain
            else:
                self.logger.warning(
                    f"audiomoth_settings.{serial}.gain {settings['gain']!r} ignored "
                    "(must be 0-4)")
        return out

    def _gain_for(self, serial: str) -> int:
        """The gain an AudioMoth runs at: its override, else audiomoth.gain."""
        return self._gain_overrides().get(
            serial, int(self.config.get("audiomoth.gain", 2)))

    # A MICROPHONE switch sent soon after a CONFIG/UPDATE, with a query in
    # between, is dropped by the firmware (1.3.2): the unit lands one switch
    # behind (found on the desk rig 2026-11-11). Waiting ~1 s after the
    # update avoids it, so MICROPHONE commands wait for this.
    _AFTER_UPDATE_S = 1.0

    def _run_audiomoth(self, args: list[str]) -> tuple[int, str]:
        if args and args[0] == "microphone":
            wait = getattr(self, "_audiomoth_quiet_after", 0.0) - time.monotonic()
            if wait > 0:
                time.sleep(wait)
        r = subprocess.run([AUDIOMOTH_CMD, *args], capture_output=True, text=True,
                           timeout=10)
        if args and args[0] in ("update", "config"):
            self._audiomoth_quiet_after = time.monotonic() + self._AFTER_UPDATE_S
        # The binary writes errors to stdout (puts()), not stderr
        return r.returncode, (r.stdout.strip() or r.stderr.strip())

    def _apply_gain_overrides(self) -> list[str]:
        """Set each connected AudioMoth that has a per-device gain, by serial,
        with the non-disruptive `update gain` (the stream keeps running).
        Returns error messages (empty when all applied)."""
        errors = []
        for serial, gain in self._gain_overrides().items():
            if serial not in self.audiomoths:
                continue  # not connected; applied when it is next configured
            rc, msg = self._run_audiomoth(["update", "gain", str(gain), serial])
            if rc == 0:
                self.logger.info(f"AudioMoth {serial} gain set to {gain} (per-device)")
            else:
                errors.append(f"{serial}: {msg}")
                self.logger.error(f"AudioMoth {serial} gain update failed: {msg}")
        return errors

    # -- Microphone input (internal MEMS / external) ------------------------
    # AudioMoth hardware >= 1.2.1 (USB Microphone firmware >= 1.3.2) can take
    # an external microphone. Each unit records through the input chosen in
    # audiomoth_settings.<serial>.input; with none chosen, the external one
    # when it has one. sync_selftest moves it to the internal mic for the
    # test (the buzzer sits next to the AudioMoth) and back.
    # plans/per-audiomoth-settings.md.

    _INPUT_RECHECK_S = 15.0  # firmware switches to a newly plugged-in mic

    _INPUT_LINE = re.compile(r"^([0-9A-Fa-f]{16}) - (.*)$")

    @classmethod
    def _parse_inputs(cls, text: str) -> dict[str, dict]:
        """`MICROPHONE` output -> serial -> {external, active}. Each unit lists
        `int`, plus `ext` when an external mic is available, with the one in
        use in parentheses, e.g. `2474750264200FAD - int (ext)`."""
        out = {}
        for line in text.splitlines():
            m = cls._INPUT_LINE.match(line.strip())
            if not m:
                continue
            tokens = m.group(2).lower().split()
            external = any(t.strip("()") == "ext" for t in tokens)
            active = "external" if "(ext)" in tokens else "internal"
            out[m.group(1).upper()] = {"external": external, "active": active}
        return out

    def _refresh_inputs(self) -> dict[str, dict]:
        """Ask every AudioMoth which inputs it has (read-only). Older firmware
        that doesn't know MICROPHONE leaves the map empty (= internal only)."""
        try:
            rc, msg = self._run_audiomoth(["microphone"])
        except Exception as e:  # binary missing, timeout
            self.logger.debug(f"AudioMoth microphone query failed: {e}")
            return self.audiomoth_inputs
        if rc == 0:
            self.audiomoth_inputs = self._parse_inputs(msg)
        else:
            self.logger.debug(f"AudioMoth microphone query failed: {msg}")
        return self.audiomoth_inputs

    def _set_input(self, serial: str, which: str) -> bool:
        """Switch one AudioMoth to `which` ("internal"/"external") and wait
        for it to report the change (~0.7 s); resend once if it doesn't."""
        for attempt in (1, 2):
            rc, msg = self._run_audiomoth(
                ["microphone", "ext" if which == "external" else "int", serial])
            if rc != 0:
                self.logger.error(f"AudioMoth {serial}: switching to the {which} "
                                  f"microphone failed: {msg}")
                return False
            deadline = time.monotonic() + 3.0
            while True:
                if self._refresh_inputs().get(serial, {}).get("active") == which:
                    self.logger.info(f"AudioMoth {serial}: using the {which} microphone")
                    return True
                if time.monotonic() > deadline:
                    break
                time.sleep(0.25)
            self.logger.warning(f"AudioMoth {serial}: still not on the {which} "
                                f"microphone after attempt {attempt}")
        self.logger.error(f"AudioMoth {serial}: switching to the {which} "
                          "microphone didn't take")
        return False

    def _input_watch(self) -> None:
        """Re-apply each AudioMoth's chosen input every _INPUT_RECHECK_S (the
        firmware switches to a mic as it's plugged in). _apply_inputs skips
        recordings and sync tests itself."""
        while not self._input_watch_stop.wait(self._INPUT_RECHECK_S):
            try:
                if self.audiomoths:
                    self._apply_inputs()
            except Exception as e:
                self.logger.debug(f"input watch: {e}")

    def _input_pref(self, serial: str) -> str | None:
        """The input chosen for this AudioMoth ("internal"/"external"), or
        None when none is (= external when it has one)."""
        raw = (self.config.get("audiomoth_settings", {}) or {}).get(serial)
        want = raw.get("input") if isinstance(raw, dict) else None
        if want in (None, ""):
            return None
        if want not in ("internal", "external"):
            self.logger.warning(
                f"audiomoth_settings.{serial}.input {want!r} ignored "
                "(want internal or external)")
            return None
        return want

    def _apply_inputs(self) -> list[str]:
        """Put every connected AudioMoth on its chosen input (external when
        none is chosen and it has one; internal when the chosen external mic
        isn't there). Not while recording or during a sync test. Returns the
        serials switched (device IDs are refreshed after, in case a switch
        re-enumerates the USB device)."""
        if getattr(self, "is_recording", False) or self._sync_lock.locked():
            return []
        switched = []
        for serial, inp in self._refresh_inputs().items():
            if serial not in self.audiomoths:
                continue
            want = self._input_pref(serial) or "external"
            if want == "external" and not inp["external"]:
                continue  # nothing to switch to; it's on internal already
            if inp["active"] != want and self._set_input(serial, want):
                switched.append(serial)
        if switched:
            self._refresh_inputs()
            self._find_audiomoths()
        self._inputs_for = frozenset(self.audiomoths)
        self._inputs_checked_at = time.monotonic()
        return switched

    def _input_for(self, serial: str) -> str:
        return self.audiomoth_inputs.get(serial, {}).get("active", "internal")

    def _input_tag(self, serial: str) -> str:
        """Live-monitor tag in the AudioMoth tool's own notation, "(ext)" or
        "(int)"; empty when the unit hasn't answered the MICROPHONE query
        (older firmware)."""
        inp = self.audiomoth_inputs.get(serial)
        if not inp:
            return ""
        return "(ext)" if inp.get("active") == "external" else "(int)"

    @command()
    def update_gain(self, gain=None):
        """Update AudioMoth gain without interrupting the audio stream: each
        connected AudioMoth, by serial, to its own gain (audiomoth_settings,
        falling back to audiomoth.gain). `gain` (legacy callers) replaces the
        fallback for this call. With no AudioMoth scanned yet, one untargeted
        update to the fallback gain."""
        default = int(self.config.get("audiomoth.gain", 2) if gain is None else gain)
        try:
            if not self.audiomoths:
                rc, msg = self._run_audiomoth(["update", "gain", str(default)])
                if rc != 0:
                    self.logger.error(f"AudioMoth gain update failed: {msg}")
                    return {"result": "Error", "error": msg}
                return {"result": "Success", "gains": {}}
            overrides = self._gain_overrides()
            gains, errors = {}, []
            for serial in self.audiomoths:
                g = overrides.get(serial, default)
                rc, msg = self._run_audiomoth(["update", "gain", str(g), serial])
                if rc == 0:
                    gains[serial] = g
                else:
                    errors.append(f"{serial}: {msg}")
                    self.logger.error(f"AudioMoth {serial} gain update failed: {msg}")
            self.logger.info(f"AudioMoth gains updated: {gains}")
            if errors:
                return {"result": "Error", "gains": gains, "error": "; ".join(errors)}
            return {"result": "Success", "gains": gains}
        except FileNotFoundError:
            return {"result": "Error", "error": "Binary not found — run setup.sh to install"}
        except subprocess.TimeoutExpired:
            return {"result": "Error", "error": "Command timed out"}
        except Exception as e:
            return {"result": "Error", "error": str(e)}


    @command()
    def list_audiomoths(self):
        """Connected AudioMoths (serial -> device ID) and each one's
        microphone input (serial -> {external, active})."""
        self._find_audiomoths()
        return {"result": "Success", "audiomoths": self.audiomoths,
                "inputs": self._refresh_inputs()}


    @command()
    def monitor(self):
        """Returns the URL of the monitoring MJPEG stream"""
        port = self.config.get("monitoring._port", 8081)
        ip = self.network.ip if hasattr(self.network, 'ip') and self.network.ip else "unknown"
        return {
            "result": "Success",
            "streaming": self.is_streaming,
            "url": f"http://{ip}:{port}/video_feed"
        }


    def _levels_snapshot(self) -> list[dict]:
        """Per-AudioMoth level/peak/clip for the controller's dashboard
        meters, resetting each one's held peak. Stale entries (monitor
        thread gone quiet for 2 s) are left out."""
        now = time.time()
        levels = []
        with self.monitor_data_lock:
            for serial, d in self.monitor_data.items():
                if now - d.get('timestamp', 0) > 2.0:
                    continue
                levels.append({
                    'serial': serial,
                    'label': self._label_for(serial),
                    'level_db': round(d.get('level_db', -200.0), 1),
                    'peak_db': round(d.get('peak_acc', d.get('peak_db', -200.0)), 1),
                    'clip_pct': round(d.get('clip_pct', 0.0), 3),
                    'clipping': bool(d.get('clipping')),
                })
                d['peak_acc'] = -200.0
        return levels

    def _publish_levels(self, interval: float) -> None:
        """audio_levels status at monitoring.levels_hz while the monitor
        threads run (habitat dashboard meters; lossy, display only)."""
        while not self.should_stop_monitoring_stream:
            time.sleep(interval)
            comm = getattr(self, 'communication', None)
            if not (comm and comm.controller_ip):
                continue
            levels = self._levels_snapshot()
            if levels:
                try:
                    comm.send_status({'type': 'audio_levels', 'levels': levels})
                except Exception as e:
                    self.logger.debug(f"audio_levels send failed: {e}")

    def _label_for(self, serial: str) -> str:
        """Return the user-defined label for a serial, or the serial itself if none is set."""
        labels = self.config.get("audiomoth_labels", {})
        return (labels.get(serial) or serial) if isinstance(labels, dict) else serial

    def _audiomoth_rates(self) -> dict[str, int]:
        """serial -> sample rate (Hz) from each AudioMoth's USB name
        ("384kHz AudioMoth USB Microphone")."""
        rates = {}
        for mic in getattr(self, "mics", None) or []:
            if "AudioMoth" not in mic.name.split(" "):
                continue
            m = re.match(r"(\d+)kHz", mic.name)
            if m:
                rates[re.split(r"-|_", mic.id)[-3]] = int(m.group(1)) * 1000
        return rates

    def _match_sample_rate(self, settle_s: float = 15.0) -> None:
        """Set the AudioMoths to audiomoth.sample_rate at start-up when any
        runs at another rate. A unit keeps the last rate it was set to, so
        the live monitor would otherwise open it at that rate until the
        first recording; at 384 kHz only one AudioMoth per Pi 5 USB 2 bus
        gets bandwidth ("Not enough bandwidth for altsetting 1", rack Pi
        2026-12-16), and the others stream nothing."""
        want = int(self.config.get("audiomoth.sample_rate", 192000))
        self._find_audiomoths()
        rates = self._audiomoth_rates()
        wrong = {s: r for s, r in rates.items() if r != want}
        if not wrong:
            return
        self.logger.info(
            f"AudioMoths not at {want} Hz ({', '.join(f'{s} {r}' for s, r in wrong.items())}); "
            f"configuring before streaming")
        n = len(self.audiomoths)
        self.configure_audiomoth()
        # The new rate re-enumerates each unit under a new name.
        end = time.monotonic() + settle_s
        while True:
            self._find_audiomoths()
            rates = self._audiomoth_rates()
            if len(rates) >= n and all(r == want for r in rates.values()):
                return
            if time.monotonic() >= end:
                self.logger.warning(
                    f"AudioMoths after configuring: {rates or 'none'} (wanted {want} Hz)")
                return
            time.sleep(1)

    def _find_audiomoths(self):
        self.audiomoths = {}  # clear stale entries before each scan
        self.mics = soundcard.all_microphones()
        for mic in self.mics:
            if "AudioMoth" in mic.name.split(" "):
                serial = re.split(r"-|_", mic.id)[-3] # Serial code, unique identifier for each audiomoth
                self.audiomoths[serial] = mic.id
        self.logger.info(f"Found {len(self.audiomoths)} audiomoths, serial numbers are {', '.join(self.audiomoths.keys())}")
        self.hardware_fault = (
            None if self.audiomoths else "No AudioMoth microphones detected"
        )

    @check()
    def _check_audiomoths(self):
        """Re-scans live (unlike CameraBase's boot-time-only hardware probe,
        AudioMoths are hot-pluggable, so a stale flag from module startup
        would be actively misleading)."""
        self._find_audiomoths()
        if not self.audiomoths:
            return False, self.hardware_fault
        if (frozenset(self.audiomoths) != self._inputs_for
                or time.monotonic() - self._inputs_checked_at > self._INPUT_RECHECK_S):
            # A unit was plugged in or removed, or a mic plugged into one (the
            # firmware switches to it): put each back on its chosen input.
            # _apply_inputs skips this mid-recording and during a sync test.
            self._apply_inputs()
        return True, f"{len(self.audiomoths)} audiomoth(s) connected"


    """Recording"""

    def _get_audio_filename(self, serial: str) -> str:
        """Build a per-audiomoth filename for the current recording segment."""
        strtime = self.facade.get_utc_time(self.facade.get_segment_start_time())
        filetype = self.config.get("recording.recording_filetype", "flac")
        label = self._label_for(serial)
        return f"{self.facade.get_filename_prefix()}_{label}_({self.facade.get_segment_id()}_{strtime}).{filetype}"


    def _start_new_recording(self) -> bool:
        """Start initial recording segments for all connected audiomoths."""
        self._recording_stop_event = threading.Event()
        self._segment_stop_event = threading.Event()
        self.audiomoth_threads = []
        self.current_recording_files = {}
        self.recording_start_time = time.time()
        self._session_clipped_samples = 0
        self._session_total_samples = 0
        self._sync_pulses_csv = None

        # Re-scan PulseAudio for fresh device IDs. The AudioMoth encodes its
        # sample rate in its USB device name, so configure_audiomoth() causes a
        # re-enumeration that invalidates any IDs stored since startup.
        self._find_audiomoths()

        if not self.audiomoths:
            # Explicit False (recording.py gates _begin_recording on it) plus
            # the module's own fault status, as CameraBase does; otherwise a
            # session runs with no audio and no fault.
            self.logger.warning("No audiomoths connected, cannot start recording")
            self.facade.send_status({
                "type": "recording_start_failed",
                "error": self.hardware_fault or "No AudioMoth microphones detected",
            })
            return False

        intended_start_at = getattr(self, "recording_intended_start_at", None)
        for serial, mic_id in self.audiomoths.items():
            filename = self._get_audio_filename(serial)
            self.current_recording_files[serial] = filename
            self.facade.add_session_file(filename)
            thread = threading.Thread(
                target=self._record_microphone_segment,
                args=(serial, mic_id, filename, intended_start_at,
                      self._segment_stop_event, self._recording_stop_event),
                daemon=True,
                name=f"audiomoth-{serial}"
            )
            self.audiomoth_threads.append(thread)
            thread.start()

        self.logger.info(f"Started {len(self.audiomoth_threads)} audiomoth recording threads")
        return True


    def _start_next_recording_segment(self) -> None:
        """Stage current files for export and start new recording segment for all audiomoths."""
        # Signal the outgoing segment's threads to finish. Without this (lost
        # in 6d3ee3b0, 2026-04) the join below just timed out and every
        # rotation leaked a recorder thread per AudioMoth that kept writing to
        # the old file after it was exported and deleted, so the space never
        # came back and the disk filled at ~1x the audio rate per rotation.
        self._segment_stop_event.set()
        for thread in self.audiomoth_threads:
            thread.join(timeout=10)
            if thread.is_alive():
                self.logger.error(
                    f"{thread.name} did not finish within 10 s of segment "
                    f"rotation; its file may still be open")

        # Stage completed segment files (audio + timestamp sidecars) for export
        for filename in self.current_recording_files.values():
            self.facade.stage_file_for_export(filename)
            timestamps_filename = f"{os.path.splitext(filename)[0]}_timestamps.txt"
            if os.path.isfile(timestamps_filename):
                self.facade.stage_file_for_export(timestamps_filename)

        # Start new segment with a fresh stop Event for its threads
        self._segment_stop_event = threading.Event()
        self.audiomoth_threads = []
        self.current_recording_files = {}

        for serial, mic_id in self.audiomoths.items():
            filename = self._get_audio_filename(serial)
            self.current_recording_files[serial] = filename
            self.facade.add_session_file(filename)
            thread = threading.Thread(
                target=self._record_microphone_segment,
                # start_at only meaningful for the first segment
                args=(serial, mic_id, filename, None,
                      self._segment_stop_event, self._recording_stop_event),
                daemon=True,
                name=f"audiomoth-{serial}"
            )
            self.audiomoth_threads.append(thread)
            thread.start()

        self.logger.info(f"Switched to recording segment {self.facade.get_segment_id()}")


    def _record_microphone_segment(self, serial: str, mic_id: str, filename: str,
                                   intended_start_at: float | None,
                                   segment_stop: threading.Event | None = None,
                                   recording_stop: threading.Event | None = None,
                                   register: bool = True) -> None:
        """Record audio from one audiomoth to a single file until segment stop or recording stop."""
        segment_stop = segment_stop or self._segment_stop_event
        recording_stop = recording_stop or self._recording_stop_event
        sample_rate = self.config.get("audiomoth.sample_rate", 192000)
        # frame_num / block_size are user-settable (Recording tab). Guard a
        # nonsensical value so a bad config can't wedge the capture loop: a
        # too-small block starves the read loop, a huge one stalls segment
        # stop. 4096..1048576 samples covers the useful range.
        frame_num = int(self.config.get("microphone.frame_num", 32768))
        block_size = int(self.config.get("microphone.block_size", 32768))
        frame_num = max(4096, min(frame_num, 1024 * 1024))
        block_size = max(4096, min(block_size, 1024 * 1024))
        clip_level = float(self.config.get("audiomoth.clip_sample_level", 0.999))
        clip_warn_pct = float(self.config.get("audiomoth.clip_warn_pct", 0.5))
        latency_probe = bool(self.config.get("microphone.latency_probe", True))
        sync_offset_ms = self._sync_offset_ms(serial) if latency_probe else None

        timestamps_filename = f"{os.path.splitext(filename)[0]}_timestamps.txt"
        if register:  # False for sync_selftest scratch recordings
            self.facade.add_session_file(timestamps_filename)

        self.logger.info(f"Recording thread started for audiomoth {serial}: {filename}")
        # Periodic "still capturing" line — one silently-dead recorder thread
        # is otherwise invisible until stop (recording.mic_throughput_log_secs,
        # 0 disables). Per-thread rather than aggregated: the serial in the
        # message disambiguates, and a rig has at most a handful of AudioMoths.
        throughput_interval = self.config.get("recording.mic_throughput_log_secs", 60)
        last_throughput_log = time.monotonic()
        blocks_since_log = 0
        seg_clipped = seg_total = 0
        seg_peak = 0.0
        try:
            microphone = soundcard.get_microphone(mic_id)
            with open(timestamps_filename, 'w') as timestamps_writer:
                if intended_start_at is not None:
                    timestamps_writer.write(f"START_AT {intended_start_at:.6f}\n")
                # Wall time immediately before the soundcard/PulseAudio recorder
                # is opened — paired with actual_start below to measure how long
                # stream setup (__enter__) actually takes. Step 0 of
                # plans/audio-video-sync-residual-validation.md.
                recorder_open_start = time.time()
                with microphone.recorder(samplerate=sample_rate, blocksize=block_size) as recorder:
                    # Timestamp the moment the recorder is open and ready — this is
                    # the tightest available proxy for when the first audio sample
                    # was captured.  Used for post-hoc alignment with video.
                    actual_start = time.time()
                    timestamps_writer.write(f"STARTED {actual_start:.6f}\n")
                    # Provenance: the gain this AudioMoth ran at (per-device
                    # override or audiomoth.gain).
                    timestamps_writer.write(f"GAIN {self._gain_for(serial)}\n")
                    timestamps_writer.write(f"INPUT {self._input_for(serial)}\n")
                    if sync_offset_ms is not None:
                        # This AudioMoth's calibrated latency-anchor offset
                        # (sync_selftest), applied by parse_mic_sidecar.
                        timestamps_writer.write(
                            f"LATENCY_OFFSET_MS {sync_offset_ms:.3f}\n")
                    # Sync-residual diagnostics. Written as "KEY value" trailer
                    # lines — audio_align.parse_mic_sidecar skips any line
                    # containing a space, so these don't perturb the block fit.
                    #   RECORDER_ENTER_MS — stream setup / __enter__ cost.
                    #   FIRST_RECORD_MS (in the loop) — a fast first read
                    #     (<< frame_num/sample_rate ms) means the samples were
                    #     already buffered at open, so sample 0 predates STARTED
                    #     and aligned audio lags video; a read of ~one full block
                    #     means it blocked waiting for capture instead.
                    enter_ms = (actual_start - recorder_open_start) * 1000
                    timestamps_writer.write(f"RECORDER_ENTER_MS {enter_ms:.1f}\n")
                    if intended_start_at is not None:
                        startup_latency_ms = (actual_start - intended_start_at) * 1000
                        timestamps_writer.write(f"STARTUP_LATENCY_MS {startup_latency_ms:.1f}\n")
                    timestamps_writer.flush()
                    with soundfile.SoundFile(filename, mode='x', samplerate=sample_rate, channels=1, subtype="PCM_16") as f:
                        first_block = True
                        samples_returned = 0
                        while not recording_stop.is_set() and not segment_stop.is_set():
                            # Timestamp BEFORE record() so it marks the start of
                            # the block, not the end (each block is frame_num /
                            # sample_rate seconds long, ~683 ms at default settings).
                            block_start = time.time()
                            data = recorder.record(numframes=frame_num)
                            samples_returned += data.shape[0]
                            if latency_probe:
                                lat_line = stream_latency_line(recorder, samples_returned)
                                if lat_line:
                                    timestamps_writer.write(lat_line)
                            timestamps_writer.write(f"{block_start}\n")
                            if first_block:
                                # See RECORDER_ENTER_MS note above. FIRST_RECORD_*
                                # only characterises the very first read of a
                                # freshly-opened stream.
                                first_block = False
                                first_record_ms = (time.time() - block_start) * 1000
                                expected_ms = frame_num / sample_rate * 1000
                                timestamps_writer.write(
                                    f"FIRST_RECORD_MS {first_record_ms:.1f}\n"
                                    f"FIRST_RECORD_SAMPLES {data.shape[0]}\n"
                                    f"FIRST_RECORD_EXPECTED_MS {expected_ms:.1f}\n"
                                )
                            f.write(data)

                            mono = data[:, 0] if data.ndim > 1 else data
                            seg_clipped += int(np.count_nonzero(
                                np.abs(mono) >= clip_level))
                            seg_total += mono.size
                            seg_peak = max(seg_peak, float(np.max(np.abs(mono))))

                            blocks_since_log += 1
                            if throughput_interval and throughput_interval > 0:
                                now_m = time.monotonic()
                                elapsed = now_m - last_throughput_log
                                if elapsed >= throughput_interval:
                                    mb = blocks_since_log * frame_num * 2 / 1_000_000
                                    self.logger.info(
                                        f"Recording alive [audiomoth {serial}]: "
                                        f"{blocks_since_log} blocks "
                                        f"(~{blocks_since_log / elapsed:.1f}/s), "
                                        f"{mb:.1f} MB in last {elapsed:.0f}s"
                                    )
                                    last_throughput_log = now_m
                                    blocks_since_log = 0

                    # Permanent per-segment data-quality record in the sidecar.
                    seg_pct = 100.0 * seg_clipped / seg_total if seg_total else 0.0
                    peak_dbfs = 20 * math.log10(max(seg_peak, 1e-10))
                    timestamps_writer.write(
                        f"SEGMENT_CLIPPED_SAMPLES {seg_clipped}\n"
                        f"SEGMENT_TOTAL_SAMPLES {seg_total}\n"
                        f"SEGMENT_CLIPPED_PCT {seg_pct:.4f}\n"
                        f"SEGMENT_PEAK_DBFS {peak_dbfs:.2f}\n")
                    self._session_clipped_samples += seg_clipped
                    self._session_total_samples += seg_total
                    if seg_pct >= clip_warn_pct:
                        self.logger.warning(
                            f"AudioMoth {serial}: {seg_pct:.2f}% of this segment "
                            f"clipped ({seg_clipped}/{seg_total} samples, peak "
                            f"{peak_dbfs:.1f} dBFS) -- gain likely too high")
        except Exception as e:
            self.logger.error(f"Recording thread error for audiomoth {serial}: {e}", exc_info=True)

        self.logger.info(f"Recording thread finished for audiomoth {serial}")


    def _check_recording_alive(self) -> tuple[bool, str | None]:
        """Report any audiomoth whose recording thread has died unexpectedly
        (e.g. a USB dropout) while the module still believes it's recording.
        self.audiomoth_threads briefly holds already-finished thread objects
        or is briefly empty during segment rotation -- that's why the caller
        (Recording._monitor_recording_health) requires multiple consecutive
        failures before reporting, rather than this method trying to
        distinguish "rotating" from "actually dead" itself."""
        dead = [t.name for t in self.audiomoth_threads if not t.is_alive()]
        if dead:
            return False, f"recording thread(s) not running: {', '.join(dead)}"
        return True, None


    def _stop_recording(self) -> bool:
        """Stop continuous recording with audiomoth-specific code"""
        try:
            self.is_recording = False
            self._recording_stop_event.set()

            # Wait for recording threads to finish writing before staging files
            for thread in self.audiomoth_threads:
                thread.join(timeout=10)
            self.audiomoth_threads = []

            # Session-level clipping summary (per-segment detail is in each
            # sidecar). A non-zero figure means some USVs were saturated --
            # drop audiomoth.gain and re-run if it matters.
            if self._session_total_samples:
                sess_pct = (100.0 * self._session_clipped_samples
                            / self._session_total_samples)
                warn = sess_pct >= float(
                    self.config.get("audiomoth.clip_warn_pct", 0.5))
                (self.logger.warning if warn else self.logger.info)(
                    f"Audio clipping this session: {sess_pct:.3f}% "
                    f"({self._session_clipped_samples} samples)")

            # Stage audio files and their timestamp sidecars for export
            for filename in self.current_recording_files.values():
                self.facade.stage_file_for_export(filename)
                timestamps_filename = f"{os.path.splitext(filename)[0]}_timestamps.txt"
                if os.path.isfile(timestamps_filename):
                    self.facade.stage_file_for_export(timestamps_filename)
            # A pulse train still running stops on _recording_stop_event;
            # wait for it so the edge log is complete before it's staged.
            with self._sync_lock:
                if self._sync_pulses_csv and os.path.isfile(self._sync_pulses_csv):
                    self.facade.stage_file_for_export(self._sync_pulses_csv)

            if self.recording_start_time is not None:
                duration = time.time() - self.recording_start_time
                if hasattr(self, 'communication') and self.communication and self.communication.controller_ip:
                    self.communication.send_status({
                        "type": "recording_stopped",
                        "duration": duration,
                        "status": "success",
                        "recording": False,
                        "message": "Recording completed successfully"
                    })
                self.logger.info("Concluded audiomoth _stop_recording")
                return True
            else:
                self.logger.error("Error: recording_start_time was None")
                if hasattr(self, 'communication') and self.communication and self.communication.controller_ip:
                    self.communication.send_status({
                        "type": "recording_stopped",
                        "status": "error",
                        "error": "Recording start time was not set, so could not create timestamps."
                    })
                return False

        except Exception as e:
            self.logger.error(f"Error stopping recording: {e}")
            if hasattr(self, 'communication') and self.communication and self.communication.controller_ip:
                self.communication.send_status({
                    "type": "recording_stopped",
                    "status": "error",
                    "error": str(e)
                })
            return False


    """A/V sync test rig (docs/AV_SYNC_TEST.md)"""

    _SYNC_MAX_PULSES = 200

    def _sync_cfg(self) -> dict:
        get = self.config.get
        return {
            "buzzer_pin": get("sync_pulse.buzzer_pin", None),
            "led_pin": get("sync_pulse.led_pin", None),
            "drive": get("sync_pulse.drive", "dc"),
            "tone_hz": float(get("sync_pulse.tone_hz", 4000)),
            "pulse_ms": float(get("sync_pulse.pulse_ms", 50)),
            "mic_distance_m": float(get("sync_pulse.mic_distance_m", 0.0)),
        }

    # The buzzer's PIO PWM overlay (25 kHz needs it; software PWM stops at
    # 10 kHz): written into config.txt by the module itself, like the TTL
    # module's LED strip lines, and a flag on /run (gone after a reboot)
    # while a written line hasn't taken effect.
    BOOT_CONFIG_TXT = boot_config.BOOT_CONFIG_TXT
    BUZZER_BLOCK = (
        "# >>> saviour: sync buzzer PWM (written by the microphone module; set the buzzer on its Sync tab)",
        "# <<< saviour: sync buzzer PWM")
    BUZZER_REBOOT_FLAG = "/run/saviour/buzzer-reboot-required"

    def _buzzer_pin(self) -> int | None:
        pin = self.config.get("sync_pulse.buzzer_pin", None)
        if isinstance(pin, bool):
            return None
        try:
            pin = int(pin)
        except (TypeError, ValueError):
            return None
        return pin if 2 <= pin <= 27 else None

    def _sync_buzzer_boot_config(self) -> dict:
        """Put `dtoverlay=pwm-pio,gpio=<buzzer_pin>` in config.txt's managed
        block while the buzzer is driven by PWM (removed otherwise), and
        report it as the `sync_pulse_status` runtime section for the Sync
        tab. A matching hand-written line elsewhere is left to do the job.
        Only as root on a Pi; never fatal."""
        pin = self._buzzer_pin()
        drive = self.config.get("sync_pulse.drive", "dc")
        line = f"dtoverlay=pwm-pio,gpio={pin}" if pin is not None and drive == "pwm" else None
        pwm_ready = pin is not None and find_pio_pwm(pin) is not None
        error = None
        path = self.BOOT_CONFIG_TXT
        if os.path.exists(path) and os.geteuid() == 0:
            try:
                with open(path) as f:
                    text = f.read()
                begin, end = self.BUZZER_BLOCK
                outside = {ln.strip() for ln in boot_config.without_block(text, begin, end)}
                want = [line] if line and line not in outside else []
                if boot_config.sync_block(path, begin, end, want):
                    self.logger.info(f"Sync buzzer: wrote {path} "
                                     f"({'; '.join(want) or 'removed the PWM line'})"
                                     f"{'; reboot to apply' if want else ''}")
                    if want and not pwm_ready:
                        os.makedirs(os.path.dirname(self.BUZZER_REBOOT_FLAG), exist_ok=True)
                        with open(self.BUZZER_REBOOT_FLAG, "w") as f:
                            f.write(line + "\n")
            except Exception as e:  # noqa: BLE001 -- the buzzer mustn't stop the module
                error = f"could not update {path}: {e}"
                self.logger.error(f"Sync buzzer: {error}")
        status = {
            "pin": pin,
            "drive": drive,
            "boot_line": line,
            "pwm_ready": pwm_ready,
            "reboot_required": bool(line) and not pwm_ready
                and os.path.exists(self.BUZZER_REBOOT_FLAG),
            "error": error,
        }
        try:
            self.config.set("sync_pulse_status", status, persist=False)
        except Exception as e:  # noqa: BLE001 -- reporting must not stop the module
            self.logger.debug(f"Could not store sync_pulse_status: {e}")
        return status

    def _sync_offset_ms(self, serial: str) -> float | None:
        """This AudioMoth's calibrated anchor offset, or None if uncalibrated.
        An entry is {"offset_ms", "calibrated_at", ...} (a bare number from
        the first 2026-11-06 calibrations is accepted too)."""
        offsets = self.config.get("audiomoth_sync_offsets_ms", {}) or {}
        try:
            value = offsets.get(serial) if isinstance(offsets, dict) else None
            if isinstance(value, dict):
                value = value.get("offset_ms")
            return None if value is None else float(value)
        except (TypeError, ValueError):
            return None

    # A self-test result only becomes a calibration when it is clean: most
    # pulses found, loud onsets (a weak onset is detected late), and a tight
    # spread. Measured on the desk rig: ~33 dB, spread ~0.3 ms.
    _CAL_MIN_DETECTED_FRAC = 0.75
    _CAL_MIN_SNR_DB = 25.0
    _CAL_MAX_MAD_MS = 1.0

    @classmethod
    def _calibration(cls, fit, onsets) -> tuple[float | None, str | None]:
        """(new offset ms, None) from one AudioMoth's self-test, or
        (None, reason) when it can't calibrate. The self-test placed sample 0
        with the offset in force (fit.latency_offset_ms); its median
        onset error is what that offset is still out by."""
        if fit.anchor != "latency" or fit.latency_offset_ms is None:
            return None, "no LAT lines (microphone.latency_probe off?)"
        found = [o for o in onsets if o is not None]
        if len(found) < max(3, cls._CAL_MIN_DETECTED_FRAC * len(onsets)):
            return None, f"only {len(found)}/{len(onsets)} pulses detected"
        offs = np.array([o.offset_ms for o in found])
        snr = float(np.median([o.snr_db for o in found]))
        if snr < cls._CAL_MIN_SNR_DB:
            return None, f"onsets too quiet ({snr:.0f} dB): move the buzzer closer"
        med = float(np.median(offs))
        mad = float(np.median(np.abs(offs - med)))
        if mad > cls._CAL_MAX_MAD_MS:
            return None, f"onsets too spread (MAD {mad:.2f} ms)"
        return round(fit.latency_offset_ms + med, 3), None

    def _store_sync_offsets(self, calibrated: dict[str, float]) -> None:
        """Save measured offsets (serial -> ms) and hand the controller the
        new config, so its copy (and any later save from the UI) has them."""
        offsets = dict(self.config.get("audiomoth_sync_offsets_ms", {}) or {})
        cfg = self._sync_cfg()
        # What it was measured under, so the UI can say when it's stale: the
        # offset holds for this sample rate / block size, and includes the
        # buzzer's start-up at this tone.
        context = {
            "calibrated_at": round(time.time(), 1),
            "sample_rate": int(self.config.get("audiomoth.sample_rate", 192000)),
            "block_size": int(self.config.get("microphone.block_size", 32768)),
            "tone_hz": cfg["tone_hz"],
            "drive": cfg["drive"],
        }
        for serial, value in calibrated.items():
            old = self._sync_offset_ms(serial)
            # Called mid-test, so this is the input the offset was measured on.
            offsets[serial] = {"offset_ms": value, **context,
                               "input": self._input_for(serial)}
            self.logger.info(
                f"sync_selftest: AudioMoth {serial} ({self._label_for(serial)}) "
                f"offset {old} -> {value} ms")
        self.config.set("audiomoth_sync_offsets_ms", offsets)
        self.facade.send_status({
            "type": "module_config_updated", "reason": "sync_selftest",
            "config": self.config.get_all()})

    def _get_sync_pulser(self) -> SyncPulser:
        """The pulser for the current config (rebuilt if the pins changed)."""
        cfg = self._sync_cfg()
        want = (cfg["buzzer_pin"], cfg["led_pin"], cfg["drive"], cfg["tone_hz"])
        p = self._sync_pulser
        if p is None or getattr(p, "config_key", None) != want:
            if p is not None:
                p.close()
            p = SyncPulser(cfg["buzzer_pin"], cfg["led_pin"], cfg["drive"], cfg["tone_hz"])
            p.config_key = want
            self._sync_pulser = p
        return p

    @classmethod
    def _pulse_args(cls, count, interval_s, pulse_ms, default_ms) -> tuple[int, float, float]:
        count = max(1, min(int(count), cls._SYNC_MAX_PULSES))
        # >= 1 s: av_sync's onset search window is ~0.7 s wide.
        interval_s = max(1.0, float(interval_s))
        pulse_ms = float(pulse_ms if pulse_ms is not None else default_ms)
        return count, interval_s, min(max(pulse_ms, 1.0), 500.0)

    def _fire_pulses(self, pulser: SyncPulser, count: int, interval_s: float,
                     pulse_ms: float, stop: threading.Event | None = None,
                     on_edge=None) -> list:
        """Fire `count` pulses with up to 30% random extra spacing, so pulse
        phase against the camera frame clock spreads across the frame."""
        edges = []
        for i in range(count):
            if stop is not None and stop.is_set():
                break
            edge = pulser.pulse(pulse_ms)
            edges.append(edge)
            if on_edge is not None:
                on_edge(edge)
            if i < count - 1:
                wait = interval_s * (1.0 + 0.3 * random.random())
                if stop is not None:
                    if stop.wait(wait):
                        break
                else:
                    time.sleep(wait)
        return edges

    @command()
    def sync_pulses(self, count: int = 10, interval_s: float = 2.0,
                    pulse_ms: float | None = None) -> dict:
        """Fire buzzer/LED pulses during a recording and log each edge to
        `<prefix>_sync_pulses_(<seg>_<utc>).csv`, which exports with the
        session; tools/av_sync_check.py then compares buzz-in-audio and
        LED-in-video against the edges. Returns immediately."""
        if not self._recording_active():
            return {"result": "error", "message": "sync_pulses needs an active recording"}
        try:
            pulser = self._get_sync_pulser()
        except ValueError as e:
            return {"result": "error", "message": str(e)}
        cfg = self._sync_cfg()
        count, interval_s, pulse_ms = self._pulse_args(
            count, interval_s, pulse_ms, cfg["pulse_ms"])
        if not self._sync_lock.acquire(blocking=False):
            return {"result": "error", "message": "a sync pulse train is already running"}

        if self._sync_pulses_csv is None:
            strtime = self.facade.get_utc_time(self.facade.get_segment_start_time())
            self._sync_pulses_csv = (
                f"{self.facade.get_filename_prefix()}_sync_pulses_"
                f"({self.facade.get_segment_id()}_{strtime}).csv")
            self.facade.add_session_file(self._sync_pulses_csv)
        path = self._sync_pulses_csv
        stop = self._recording_stop_event

        def _run():
            try:
                new = not os.path.isfile(path)
                with open(path, "a") as f:
                    if new:
                        f.write("edge_on_ns,edge_spread_ns,edge_off_ns,pulse_ms,"
                                "buzzer_pin,led_pin,drive,tone_hz,mic_distance_m\n")

                    def log(e):
                        f.write(f"{e.on_ns},{e.on_spread_ns},{e.off_ns},{pulse_ms},"
                                f"{cfg['buzzer_pin']},{cfg['led_pin']},{cfg['drive']},"
                                f"{cfg['tone_hz']},{cfg['mic_distance_m']}\n")
                        f.flush()

                    edges = self._fire_pulses(pulser, count, interval_s, pulse_ms,
                                              stop=stop, on_edge=log)
                self.logger.info(f"sync_pulses: fired {len(edges)} pulse(s) -> {path}")
            except Exception as e:
                self.logger.error(f"sync_pulses failed: {e}", exc_info=True)
            finally:
                self._sync_lock.release()

        threading.Thread(target=_run, daemon=True, name="sync-pulses").start()
        return {"result": "started", "count": count, "interval_s": interval_s,
                "pulse_ms": pulse_ms}

    @command()
    def sync_selftest(self, pulses: int = 10, interval_s: float = 1.2,
                      pulse_ms: float | None = None, lead_s: float = 4.0,
                      keep_audio: bool = False, calibrate: bool = True,
                      mic_input: str = "internal",
                      external_distance_m: float | None = None) -> dict:
        """Measure buzz edge -> audio onset on every AudioMoth, outside a
        session: records to a scratch dir through the same recorder code as
        a real segment, fires `pulses` buzzes, times each onset with the
        aligner's own anchor (audio_align.parse_mic_sidecar) and sends a
        `sync_selftest_result` status. Returns immediately.

        With `calibrate`, each AudioMoth with a clean result gets its
        anchor offset (audiomoth_sync_offsets_ms) updated, so later
        recordings place its audio on the measured truth.

        `mic_input`: "internal" (default) moves units on an external mic to
        their internal one for the test (next to the buzzer) and back after;
        "current" leaves every unit on its active mic, to compare inputs.
        Only internal-mic results are stored as calibration. With
        `external_distance_m`, units on the external mic have that
        buzzer-to-mic flight time removed instead of
        `sync_pulse.mic_distance_m`."""
        if mic_input not in ("internal", "current"):
            return {"result": "error",
                    "message": "mic_input must be 'internal' or 'current'"}
        if external_distance_m is not None:
            try:
                external_distance_m = float(external_distance_m)
            except (TypeError, ValueError):
                external_distance_m = -1.0
            if not 0 <= external_distance_m <= 100:
                return {"result": "error",
                        "message": "external_distance_m must be 0-100 m"}
        if self._recording_active():
            return {"result": "error", "message": "not while recording -- use sync_pulses"}
        try:
            pulser = self._get_sync_pulser()
        except ValueError as e:
            return {"result": "error", "message": str(e)}
        if pulser.buzzer_pin is None:
            return {"result": "error", "message": "sync_pulse.buzzer_pin is not configured"}
        pulses, interval_s, pulse_ms = self._pulse_args(
            pulses, interval_s, pulse_ms, self._sync_cfg()["pulse_ms"])
        if not self._sync_lock.acquire(blocking=False):
            return {"result": "error", "message": "a sync test is already running"}

        def _run():
            try:
                result = self._run_sync_selftest(
                    pulser, pulses, interval_s, pulse_ms,
                    max(2.0, float(lead_s)), bool(keep_audio), bool(calibrate),
                    mic_input, external_distance_m)
            except Exception as e:
                self.logger.error(f"sync_selftest failed: {e}", exc_info=True)
                result = {"status": "error", "message": str(e)}
            finally:
                self._sync_lock.release()
            self.last_sync_selftest = result
            self.facade.send_status({"type": "sync_selftest_result", **result})

        threading.Thread(target=_run, daemon=True, name="sync-selftest").start()
        return {"result": "started", "pulses": pulses, "interval_s": interval_s,
                "pulse_ms": pulse_ms, "mic_input": mic_input}

    def _run_sync_selftest(self, pulser: SyncPulser, pulses: int, interval_s: float,
                           pulse_ms: float, lead_s: float, keep_audio: bool,
                           calibrate: bool = True, mic_input: str = "internal",
                           external_distance_m: float | None = None) -> dict:
        self._find_audiomoths()
        if not self.audiomoths:
            return {"status": "error", "message": "No AudioMoth microphones detected"}
        # Units recording through an external mic are tested on their
        # internal one, which sits next to the buzzer (no flight time to
        # guess); they go back to external afterwards, whatever happens.
        # mic_input="current" leaves them be (comparing the two inputs).
        inputs = self._refresh_inputs()
        to_internal = [] if mic_input == "current" else [
            s for s, inp in inputs.items()
            if s in self.audiomoths and inp["active"] == "external"]
        switched = [s for s in to_internal if self._set_input(s, "internal")]
        if switched:
            time.sleep(1.0)
            self._refresh_inputs()
            self._find_audiomoths()
        try:
            result = self._sync_selftest_body(
                pulser, pulses, interval_s, pulse_ms, lead_s, keep_audio, calibrate,
                external_distance_m)
            result["mic_input"] = mic_input
            return result
        finally:
            for s in switched:
                self._set_input(s, "external")
            if switched:
                self._refresh_inputs()
                self._find_audiomoths()

    def _sync_selftest_body(self, pulser: SyncPulser, pulses: int, interval_s: float,
                            pulse_ms: float, lead_s: float, keep_audio: bool,
                            calibrate: bool,
                            external_distance_m: float | None = None) -> dict:
        from src.controller.audio_align import parse_mic_sidecar
        from src.shared import av_sync

        cfg = self._sync_cfg()
        scratch = tempfile.mkdtemp(prefix="saviour-sync-selftest-")
        seg_stop, rec_stop = threading.Event(), threading.Event()
        threads, files = [], {}
        for serial, mic_id in self.audiomoths.items():
            path = os.path.join(scratch, f"selftest_{self._label_for(serial)}.flac")
            files[serial] = path
            t = threading.Thread(
                target=self._record_microphone_segment,
                args=(serial, mic_id, path, None, seg_stop, rec_stop),
                kwargs={"register": False}, daemon=True, name=f"selftest-{serial}")
            threads.append(t)
            t.start()
        try:
            time.sleep(lead_s)  # past the first-read priming, enough blocks to fit
            edges = self._fire_pulses(pulser, pulses, interval_s, pulse_ms)
            time.sleep(1.5)
        finally:
            seg_stop.set()
            for t in threads:
                t.join(timeout=10)
        edge_ns = [e.on_ns for e in edges]

        per_mic, calibrated = {}, {}
        for serial, path in files.items():
            sidecar = f"{os.path.splitext(path)[0]}_timestamps.txt"
            label = self._label_for(serial)
            if not (os.path.isfile(path) and os.path.isfile(sidecar)):
                per_mic[label] = {"serial": serial, "error": "no recording produced"}
                continue
            fit = parse_mic_sidecar(sidecar, path)
            mic_input = self._input_for(serial)
            distance = cfg["mic_distance_m"]
            if mic_input == "external" and external_distance_m is not None:
                distance = external_distance_m
            onsets = av_sync.audio_onsets(
                path, fit.sample0_wall_ns, fit.measured_rate_hz, edge_ns,
                mic_distance_m=distance)
            per_mic[label] = {
                "serial": serial,
                "input": mic_input,
                "mic_distance_m": distance,
                **av_sync.summarise([o.offset_ms if o else None for o in onsets]),
                "offsets_ms": [round(o.offset_ms, 2) if o else None for o in onsets],
                "snr_db": [round(o.snr_db, 1) if o else None for o in onsets],
                "fit_rate_hz": round(fit.measured_rate_hz, 1),
                "fit_residual_p95_ms": round(fit.residual_p95_ms, 2),
                "frame_num": fit.frame_num,
                "anchor": fit.anchor,
                "latency_offset_ms": fit.latency_offset_ms,
                "latency_offset_calibrated": fit.latency_offset_calibrated,
            }
            new_offset, why_not = self._calibration(fit, onsets)
            if not why_not and mic_input == "external":
                # Stored offsets come from the internal mic (the default
                # test) until the two inputs are shown to agree.
                why_not = "measured on the external mic (calibration uses the internal mic)"
            per_mic[label]["measured_offset_ms"] = new_offset
            if why_not:
                per_mic[label]["calibration_skipped"] = why_not
            elif calibrate:
                calibrated[serial] = new_offset

        result = {
            "status": "ok",
            "timestamp": time.time(),
            "pulses": len(edges),
            "interval_s": interval_s,
            "pulse_ms": pulse_ms,
            "drive": cfg["drive"],
            "tone_hz": cfg["tone_hz"],
            "pwm_backend": getattr(pulser, "pwm_backend", None),
            "mic_distance_m": cfg["mic_distance_m"],
            "edge_spread_us_max": round(
                max((e.on_spread_ns for e in edges), default=0) / 1e3, 1),
            "block_size": int(self.config.get("microphone.block_size", 32768)),
            "microphones": per_mic,
            "calibrated": {self._label_for(s): v for s, v in calibrated.items()},
            "sign": "positive offset = audio onset placed after the GPIO edge",
        }
        if calibrated:
            self._store_sync_offsets(calibrated)
        with open(os.path.join(scratch, "sync_selftest.json"), "w") as f:
            json.dump(result, f, indent=2)
        if keep_audio:
            result["scratch_dir"] = scratch
        else:
            shutil.rmtree(scratch, ignore_errors=True)
        for label, r in per_mic.items():
            self.logger.info(
                f"sync_selftest {label}: {r.get('detected', 0)}/{r.get('n', 0)} "
                f"detected, mean {r.get('mean_ms')} ms, sd {r.get('std_ms')} ms")
        return result

    """Monitoring stream"""

    def _monitoring_params(self):
        """Return sanitized (freq_lo_hz, freq_hi_hz, time_window_s) from config."""
        sample_rate = self.config.get("audiomoth.sample_rate", 192000)
        nyquist = sample_rate / 2

        freq_lo = int(self.config.get("monitoring.freq_lo_hz", 20_000))
        freq_hi = int(self.config.get("monitoring.freq_hi_hz", 70_000))
        time_window = float(self.config.get("monitoring.time_window_s", 3.0))

        # Clamp each to [0, nyquist]
        freq_lo = max(0, min(freq_lo, int(nyquist)))
        freq_hi = max(0, min(freq_hi, int(nyquist)))

        # Ensure at least 1 kHz separation; swap if inverted
        if freq_lo >= freq_hi:
            self.logger.warning(
                f"monitoring.freq_lo_hz ({freq_lo}) >= freq_hi_hz ({freq_hi}); swapping"
            )
            freq_lo, freq_hi = freq_hi, freq_lo
        if freq_hi - freq_lo < 1000:
            freq_hi = min(int(nyquist), freq_lo + 1000)

        # Time window: between 0.5 s and 60 s
        time_window = max(0.5, min(time_window, 60.0))

        return freq_lo, freq_hi, time_window


    def _monitor_audiomoth(self, serial: str, mic_id: str) -> None:
        """
        Continuously read short audio blocks from one audiomoth and compute
        level (dBFS) and FFT spectrum. Writes results to self.monitor_data.

        Runs as a separate recorder from the recording thread — PulseAudio/
        PipeWire supports multiple simultaneous readers on the same device.
        """
        sample_rate = self.config.get("audiomoth.sample_rate", 192000)
        fft_size = self.config.get("monitoring._fft_size", 4096)  # ~21ms at 192kHz
        clip_level = float(self.config.get("audiomoth.clip_sample_level", 0.999))
        clip_warn_pct = float(self.config.get("audiomoth.clip_warn_pct", 0.5))
        # Rolling window ~= the spectrogram's time window, so "CLIPPING" tracks
        # what's visible on screen; a one-block transient can't trip it.
        clip_window_blocks = max(1, round(3.0 * sample_rate / fft_size))
        self._clip_frac_history[serial] = collections.deque(
            maxlen=clip_window_blocks)

        self.logger.info(f"Monitor thread started for audiomoth {serial}")
        try:
            microphone = soundcard.get_microphone(mic_id)
            window = np.hanning(fft_size)
            window_sum = np.sum(window) / 2
            freqs = np.fft.rfftfreq(fft_size, d=1.0 / sample_rate)
            # Downsample factor for waveform display (512 pts per ~21ms block)
            waveform_ds_factor = max(1, fft_size // 512)
            # RMS history: one entry every RMS_DECIMATE blocks (~10 Hz at 192kHz/4096)
            RMS_DECIMATE = max(1, int(sample_rate / fft_size / 10))
            _block_count = 0

            with microphone.recorder(samplerate=sample_rate, blocksize=fft_size) as recorder:
                while not self.should_stop_monitoring_stream:
                    data = recorder.record(numframes=fft_size)
                    mono = data[:, 0] if data.ndim > 1 else data
                    _block_count += 1

                    # RMS level in dBFS
                    rms = np.sqrt(np.mean(mono ** 2))
                    level_db = float(20 * np.log10(max(rms, 1e-10)))

                    # Peak level in dBFS
                    peak = np.max(np.abs(mono))
                    peak_db = float(20 * np.log10(max(peak, 1e-10)))

                    # Rolling clipped-sample fraction over ~3 s
                    hist = self._clip_frac_history.get(serial)
                    if hist is not None:
                        hist.append(float(np.mean(np.abs(mono) >= clip_level)))
                        clip_pct = float(np.mean(hist)) * 100.0 if hist else 0.0
                    else:
                        clip_pct = 0.0
                    clipping = clip_pct >= clip_warn_pct

                    # Windowed FFT magnitude spectrum in dBFS
                    fft_vals = np.abs(np.fft.rfft(mono * window))
                    spectrum_db = 20 * np.log10(fft_vals / window_sum + 1e-10)

                    # Downsampled waveform for oscilloscope view
                    waveform_ds = mono[::waveform_ds_factor].astype(np.float32)

                    _, _, time_window_s = self._monitoring_params()
                    spec_cols = max(10, int(time_window_s * sample_rate / fft_size))
                    with self.monitor_data_lock:
                        prev      = self.monitor_data.get(serial, {})
                        # Loudest block since _publish_levels last read it,
                        # so a short call between two sends still shows.
                        peak_acc  = max(prev.get('peak_acc', -200.0), peak_db)
                        prev_buf  = prev.get('spec_buffer', [])
                        prev_rms  = prev.get('rms_history', [])
                        new_buf   = (prev_buf + [spectrum_db])[-spec_cols:]
                        # ~600 entries at RMS_DECIMATE cadence ≈ 60 s of history
                        new_rms   = (prev_rms + [level_db])[-600:] \
                                    if _block_count % RMS_DECIMATE == 0 else prev_rms
                        self.monitor_data[serial] = {
                            'level_db':    level_db,
                            'peak_db':     peak_db,
                            'spec_buffer': new_buf,
                            'freqs':       freqs,
                            'waveform':    waveform_ds,
                            'rms_history': new_rms,
                            'clip_pct':    clip_pct,
                            'clipping':    clipping,
                            'peak_acc':    peak_acc,
                            'timestamp':   time.time(),
                        }
                        self._monitor_clip_pct = max(
                            (d.get('clip_pct', 0.0)
                             for d in self.monitor_data.values()), default=0.0)
        except Exception as e:
            self.logger.error(f"Monitor thread error for audiomoth {serial}: {e}")
        finally:
            # Remove the entry so the meter disappears immediately rather than
            # showing NO SIG indefinitely after disconnection or thread failure.
            with self.monitor_data_lock:
                self.monitor_data.pop(serial, None)
                self._monitor_clip_pct = max(
                    (d.get('clip_pct', 0.0)
                     for d in self.monitor_data.values()), default=0.0)
            self.peak_hold_data.pop(serial, None)
            self._clip_frac_history.pop(serial, None)

        self.logger.info(f"Monitor thread finished for audiomoth {serial}")


    # -----------------------------------------------------------------------
    # Cell renderer (shared between stacked and grid layouts)
    # -----------------------------------------------------------------------

    def _monitor_palette(self) -> tuple[tuple, list]:
        """(base palette stops, call bands) from the monitoring config.

        `monitoring.colour_mode` is "palette" (one palette for the whole
        image) or "bands" (call bands, grey elsewhere); unset = bands if any
        are on. `monitoring.colormap` names a built-in palette;
        `colormap_stops` (written by the controller for a custom palette)
        wins when set. `call_bands` that don't parse are logged once and
        ignored, so a bad setting never blanks the monitor. Cached on the
        raw settings."""
        mode = self.config.get("monitoring.colour_mode", "")  # unset = auto
        name = self.config.get("monitoring.colormap", palette.default_palette())
        stops = self.config.get("monitoring.colormap_stops") or None
        raw_bands = self.config.get("monitoring.call_bands") or []
        key = json.dumps([mode, name, stops, raw_bands], sort_keys=True, default=str)
        cached = getattr(self, "_palette_cache", None)
        if cached and cached[0] == key:
            return cached[1], cached[2]
        base, bands, problem = palette.resolve_colouring(mode, name, stops, raw_bands)
        if problem:
            self.logger.warning(f"monitoring.call_bands ignored: {problem}")
        self._palette_cache = (key, base, bands)
        return base, bands

    @staticmethod
    def _draw_band_key(cell: np.ndarray, bands: list, px0: int, py0: int,
                       plot_h: int, lo_hz: float, hi_hz: float) -> None:
        """A coloured bar down the plot's left edge over each call band's
        rows, and the band's label at its top when there's room: the
        colour key for band colouring, always on screen."""
        span = hi_hz - lo_hz
        if span <= 0:
            return
        for band in bands:
            b_lo, b_hi = max(band.lo_hz, lo_hz), min(band.hi_hz, hi_hz)
            if b_hi <= b_lo:
                continue  # band entirely outside the plotted range
            y_top = py0 + int((hi_hz - b_hi) / span * plot_h)
            y_bot = py0 + int((hi_hz - b_lo) / span * plot_h)
            colour = palette.band_key_colour(band)
            cv2.rectangle(cell, (px0, y_top), (px0 + 2, max(y_top, y_bot - 1)),
                          colour, -1)
            if band.label and y_bot - y_top >= 16:
                cv2.putText(cell, band.label, (px0 + 6, y_top + 13),
                            cv2.FONT_HERSHEY_SIMPLEX, 0.42, colour, 1,
                            cv2.LINE_AA)

    # Time axis under the live spectrogram: the newest column is "0" at the
    # right edge, older ones to the left in seconds. Steps are the smallest
    # from this list that keeps labels >= TIME_TICK_MIN_PX apart (on a
    # narrow plot, the largest step that fits in the window).
    TIME_TICK_STEPS = (0.25, 0.5, 1.0, 2.0, 5.0, 10.0, 15.0, 30.0, 60.0)
    TIME_TICK_MIN_PX = 110
    TIME_AXIS_MIN_PLOT_H = 50   # smaller plots skip the axis (it would hide calls)

    @classmethod
    def _time_ticks(cls, span_s: float, plot_w: int) -> list[tuple[float, int]]:
        """[(seconds_ago, x offset from the plot's left edge)] for a plot
        plot_w px wide showing the last span_s seconds; 0 s at the right."""
        if span_s <= 0 or plot_w <= 0:
            return []
        px_per_s = plot_w / span_s
        step = next((st for st in cls.TIME_TICK_STEPS
                     if st <= span_s and st * px_per_s >= cls.TIME_TICK_MIN_PX), None)
        if step is None:  # narrow plot: the largest step the window holds
            step = max((st for st in cls.TIME_TICK_STEPS if st <= span_s), default=None)
        if step is None:
            return [(0.0, plot_w)]
        ticks = []
        k = 0
        while k * step <= span_s + 1e-9:
            t = k * step
            ticks.append((t, int(round(plot_w - t * px_per_s))))
            k += 1
        return ticks

    @staticmethod
    def _tick_label(t: float) -> str:
        if t == 0:
            return "0"
        return f"-{t:g}"

    def _draw_time_axis(self, cell: np.ndarray, px0: int, px1: int, py1: int,
                        span_s: float) -> None:
        """Ticks along the bottom edge inside the plot, labels just above
        them (outlined so they read on any colour); unit on the oldest."""
        ticks = self._time_ticks(span_s, px1 - px0)
        font, scale = cv2.FONT_HERSHEY_SIMPLEX, 0.3
        last = len(ticks) - 1
        for i, (t, dx) in enumerate(ticks):
            x = px0 + dx
            cv2.line(cell, (x, py1 - 4), (x, py1), (170, 170, 170), 1)
            txt = self._tick_label(t) + (" s" if i == last and t > 0 else "")
            (tw, _), _ = cv2.getTextSize(txt, font, scale, 1)
            # Right of the tick, except at the right edge (0 s) where it
            # sits left of it; never past the plot's left edge.
            tx = x - tw - 2 if dx >= (px1 - px0) - tw - 4 else x + 2
            tx = max(px0 + 2, tx)
            ty = py1 - 5
            cv2.putText(cell, txt, (tx, ty), font, scale, (0, 0, 0), 3, cv2.LINE_AA)
            cv2.putText(cell, txt, (tx, ty), font, scale, (190, 190, 190), 1, cv2.LINE_AA)

    def _render_cell(self, cell_w: int, cell_h: int, serial: str, data: dict,
                     mode: str, freq_range: str, sample_rate: int,
                     bare: bool = False) -> np.ndarray:
        """Render one AudioMoth panel onto a (cell_h, cell_w, 3) uint8 array.

        bare: the plot alone, no header text or side meter (per-AudioMoth
        tiles, /video_feed/<serial>: the page draws label and meter).

        mode:       'spectrogram' | 'spectrogram_compact' | 'spectrum' | 'peaks'
        freq_range: 'band' (configured lo–hi) | 'full' (0–Nyquist)  (ignored for peaks)
        """
        # The level/gain meter now sits as a thin vertical bar to the RIGHT of
        # the spectrogram/spectrum plot (see the meter block below), not as a
        # wide strip beneath it — so the plot keeps almost the full cell height.
        # 'spectrogram_compact' drops the meter entirely for space-constrained
        # dashboard tiles where only the vocalisation content matters.
        DRAW_SIDE_METER = mode in ('spectrogram', 'spectrum') and not bare
        METER_W      = 12
        METER_GUTTER = 40 if DRAW_SIDE_METER else 0  # bar + ticks + dB labels
        PLOT_H = cell_h - (8 if bare else 45)   # header 30 + breathing room
        PADDING  = 12
        LABEL_W  = 28
        DB_MIN, DB_MAX = -80, 0
        PEAK_HOLD_DURATION = float(self.config.get("monitoring.peak_hold_s", 2.0))

        px0 = PADDING + LABEL_W
        px1 = cell_w - PADDING - METER_GUTTER
        pw  = px1 - px0
        py0 = 4 if bare else 30
        py1 = py0 + PLOT_H

        nyquist     = sample_rate / 2
        level_db    = data.get('level_db', DB_MIN)
        peak_db     = data.get('peak_db',  DB_MIN)
        spec_buf    = data.get('spec_buffer', [])
        freqs       = data.get('freqs')
        timestamp   = data.get('timestamp', 0)
        is_stale    = (time.time() - timestamp) > 0.5

        cell = np.zeros((cell_h, cell_w, 3), dtype=np.uint8)

        # ── Header ──────────────────────────────────────────────────────────
        display_name  = self._label_for(serial)
        if tag := self._input_tag(serial):
            display_name = f"{display_name} {tag}"
        header_colour = (80, 80, 80) if is_stale else (200, 200, 200)
        hdr = f"{display_name}  RMS {level_db:.1f} dBFS  Peak {peak_db:.1f} dBFS"
        if not bare:
            cv2.putText(cell, hdr, (PADDING, 22),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.45, header_colour, 1)
        # Clipping indicator -- a coarse "your gain is too high" flag for setup.
        if data.get('clipping') and not is_stale and not bare:
            (tw, _), _ = cv2.getTextSize(hdr, cv2.FONT_HERSHEY_SIMPLEX, 0.45, 1)
            cv2.putText(cell, f"  CLIP {data.get('clip_pct', 0.0):.1f}%",
                        (PADDING + tw, 22), cv2.FONT_HERSHEY_SIMPLEX, 0.45,
                        (60, 60, 255), 2)

        # ── Peaks-only view — large level meter, no spectrum ─────────────────
        if mode == 'peaks':
            mx0 = PADDING + LABEL_W
            mx1 = cell_w - PADDING
            mw  = mx1 - mx0
            my0 = 32
            my1 = cell_h - 24

            now  = time.time()
            hold = self.peak_hold_data.get(serial, {'value_db': DB_MIN, 'time': 0.0})
            if peak_db >= hold['value_db'] or (now - hold['time']) > PEAK_HOLD_DURATION:
                self.peak_hold_data[serial] = {'value_db': peak_db, 'time': now}
                hold_db = peak_db
            else:
                hold_db = hold['value_db']

            if not is_stale:
                level_norm = max(0.0, min(1.0, (level_db - DB_MIN) / (DB_MAX - DB_MIN)))
                bar_colour = (
                    (0, 50, 220) if level_norm > 0.85 else
                    (0, 140, 230) if level_norm > 0.65 else
                    (0, 200, 80)
                )
                cv2.rectangle(cell, (mx0, my0), (mx0 + int(level_norm * mw), my1),
                              bar_colour, -1)
                hold_x = mx0 + int(
                    max(0.0, min(1.0, (hold_db - DB_MIN) / (DB_MAX - DB_MIN))) * mw
                )
                cv2.line(cell, (hold_x, my0), (hold_x, my1), (255, 255, 255), 2)
            else:
                cv2.rectangle(cell, (mx0, my0), (mx1, my1), (30, 30, 30), -1)
                msg = "NO SIGNAL"
                (tw, th), _ = cv2.getTextSize(msg, cv2.FONT_HERSHEY_SIMPLEX, 0.5, 1)
                cv2.putText(cell, msg,
                            (mx0 + (mw - tw) // 2, my0 + (my1 - my0 + th) // 2),
                            cv2.FONT_HERSHEY_SIMPLEX, 0.5, (60, 60, 60), 1)

            cv2.rectangle(cell, (mx0, my0), (mx1, my1), (80, 80, 80), 1)
            for db_tick in [DB_MIN, -60, -40, -20, -10, DB_MAX]:
                tx = mx0 + int((db_tick - DB_MIN) / (DB_MAX - DB_MIN) * mw)
                cv2.line(cell, (tx, my1), (tx, my1 + 4), (100, 100, 100), 1)
                cv2.putText(cell, str(db_tick), (tx - 6, my1 + 13),
                            cv2.FONT_HERSHEY_SIMPLEX, 0.26, (100, 100, 100), 1)
            return cell

        # ── Waveform / oscilloscope view ─────────────────────────────────────
        if mode == 'waveform':
            px0 = PADDING + LABEL_W
            px1 = cell_w - PADDING
            pw  = px1 - px0
            py0 = 4 if bare else 32
            py1 = cell_h - (4 if bare else 20)
            ph  = py1 - py0
            mid_y = (py0 + py1) // 2

            cv2.rectangle(cell, (px0, py0), (px1, py1), (20, 20, 20), -1)
            cv2.line(cell, (px0, mid_y), (px1, mid_y), (40, 40, 40), 1)

            waveform = data.get('waveform')
            if waveform is not None and len(waveform) > 1 and not is_stale:
                n = len(waveform)
                xs = np.linspace(px0, px1, n).astype(np.int32)
                ys = np.clip(
                    (mid_y - waveform * (ph / 2)).astype(np.int32),
                    py0, py1
                )
                pts = np.stack([xs, ys], axis=1).reshape(-1, 1, 2)
                cv2.polylines(cell, [pts], False, (0, 200, 80), 1)
                if float(np.max(np.abs(waveform))) > 0.98:
                    cv2.putText(cell, "CLIP", (px1 - 38, py0 + 14),
                                cv2.FONT_HERSHEY_SIMPLEX, 0.38, (0, 60, 240), 1)
            else:
                cv2.rectangle(cell, (px0, py0), (px1, py1), (30, 30, 30), -1)
                msg = "NO SIGNAL"
                (tw, th), _ = cv2.getTextSize(msg, cv2.FONT_HERSHEY_SIMPLEX, 0.5, 1)
                cv2.putText(cell, msg,
                            (px0 + (pw - tw) // 2, py0 + (ph + th) // 2),
                            cv2.FONT_HERSHEY_SIMPLEX, 0.5, (60, 60, 60), 1)

            cv2.putText(cell, "+1", (2, py0 + 10),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.28, (80, 80, 80), 1)
            cv2.putText(cell, " 0", (2, mid_y + 4),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.28, (80, 80, 80), 1)
            cv2.putText(cell, "-1", (2, py1),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.28, (80, 80, 80), 1)
            cv2.rectangle(cell, (px0, py0), (px1, py1), (80, 80, 80), 1)
            return cell

        # ── RMS history view ─────────────────────────────────────────────────
        if mode == 'history':
            px0 = PADDING + LABEL_W
            px1 = cell_w - PADDING
            pw  = px1 - px0
            py0 = 4 if bare else 32
            py1 = cell_h - (4 if bare else 20)
            ph  = py1 - py0

            cv2.rectangle(cell, (px0, py0), (px1, py1), (20, 20, 20), -1)

            rms_history = data.get('rms_history', [])
            if rms_history and not is_stale:
                for db_g in [-60, -40, -20]:
                    gy = int(py1 - (db_g - DB_MIN) / (DB_MAX - DB_MIN) * ph)
                    cv2.line(cell, (px0, gy), (px1, gy), (35, 35, 35), 1)
                    cv2.putText(cell, str(db_g), (2, gy + 4),
                                cv2.FONT_HERSHEY_SIMPLEX, 0.26, (80, 80, 80), 1)
                hist = np.array(rms_history, dtype=np.float32)
                n = len(hist)
                xs = np.linspace(px0, px1, n).astype(np.int32)
                ys = np.clip(
                    py1 - ((hist - DB_MIN) / (DB_MAX - DB_MIN) * ph).astype(np.int32),
                    py0, py1
                )
                pts = np.stack([xs, ys], axis=1).reshape(-1, 1, 2)
                cv2.polylines(cell, [pts], False, (0, 200, 80), 1)
            else:
                cv2.rectangle(cell, (px0, py0), (px1, py1), (30, 30, 30), -1)
                msg = "NO SIGNAL"
                (tw, th), _ = cv2.getTextSize(msg, cv2.FONT_HERSHEY_SIMPLEX, 0.5, 1)
                cv2.putText(cell, msg,
                            (px0 + (pw - tw) // 2, py0 + (ph + th) // 2),
                            cv2.FONT_HERSHEY_SIMPLEX, 0.5, (60, 60, 60), 1)

            cv2.rectangle(cell, (px0, py0), (px1, py1), (80, 80, 80), 1)
            n_hist = len(rms_history) if rms_history else 0
            dur_s = round(n_hist * 5 * 4096 / max(sample_rate, 1))
            cv2.putText(cell, f"← ~{dur_s}s", (px0, py1 + 13),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.28, (80, 80, 80), 1)
            return cell

        # ── Band-power bars ──────────────────────────────────────────────────
        if mode == 'band_power':
            freq_lo_hz, freq_hi_hz, _ = self._monitoring_params()
            bx0 = PADDING
            bx1 = cell_w - PADDING
            bw  = bx1 - bx0
            py0 = 32

            spec_buf  = data.get('spec_buffer', [])
            freqs_arr = data.get('freqs')
            n_bins    = len(freqs_arr) if freqs_arr is not None else 0

            bands = [
                (0,           freq_lo_hz,    "Noise",  (0, 130, 60)),
                (freq_lo_hz,  freq_hi_hz,    "Target", (0, 180, 255)),
                (freq_hi_hz,  int(nyquist),  "High",   (0, 130, 60)),
            ]

            bar_h, gap = 22, 8
            for i, (lo, hi, label, bar_colour) in enumerate(bands):
                by0 = py0 + i * (bar_h + gap)
                by1 = by0 + bar_h

                if spec_buf and n_bins and not is_stale:
                    bin_lo   = int(lo / nyquist * n_bins)
                    bin_hi   = max(bin_lo + 1, int(hi / nyquist * n_bins))
                    band_db  = float(np.mean(spec_buf[-1][bin_lo:bin_hi]))
                else:
                    band_db = DB_MIN

                cv2.rectangle(cell, (bx0, by0), (bx1, by1), (20, 20, 20), -1)
                norm = max(0.0, min(1.0, (band_db - DB_MIN) / (DB_MAX - DB_MIN)))
                cv2.rectangle(cell, (bx0, by0),
                              (bx0 + int(norm * bw), by1), bar_colour, -1)
                cv2.rectangle(cell, (bx0, by0), (bx1, by1), (60, 60, 60), 1)

                lo_k = lo / 1000
                hi_k = hi / 1000
                lo_str = f"{lo_k:.0f}k" if lo_k == int(lo_k) else f"{lo_k:.1f}k"
                hi_str = f"{hi_k:.0f}k" if hi_k == int(hi_k) else f"{hi_k:.1f}k"
                lbl = f"{label} {lo_str}–{hi_str}:  {band_db:.0f} dBFS"
                cv2.putText(cell, lbl, (bx0 + 6, by0 + 15),
                            cv2.FONT_HERSHEY_SIMPLEX, 0.35, (200, 200, 200), 1)

            return cell

        # ── Frequency bounds for this render ────────────────────────────────
        freq_lo_hz, freq_hi_hz, _ = self._monitoring_params()
        plot_lo_hz = 0          if freq_range == 'full' else freq_lo_hz
        plot_hi_hz = int(nyquist) if freq_range == 'full' else freq_hi_hz

        # ── Plot area ───────────────────────────────────────────────────────
        if mode == 'spectrum':
            cv2.rectangle(cell, (px0, py0), (px1, py1), (30, 30, 30), -1)
            if spec_buf and freqs is not None and not is_stale:
                frame_db = spec_buf[-1]
                n_bins   = len(frame_db)
                bin_lo   = max(0, int(plot_lo_hz / nyquist * n_bins))
                bin_hi   = min(n_bins, max(bin_lo + 1, int(plot_hi_hz / nyquist * n_bins)))
                sl_db    = frame_db[bin_lo:bin_hi]
                sl_freqs = freqs[bin_lo:bin_hi]

                # Horizontal dB grid lines
                for db_g in [-60, -40, -20]:
                    gy = int(py1 - (db_g - DB_MIN) / (DB_MAX - DB_MIN) * PLOT_H)
                    cv2.line(cell, (px0, gy), (px1, gy), (45, 45, 45), 1)

                # Spectrum polyline
                freq_span = plot_hi_hz - plot_lo_hz
                if freq_span > 0 and len(sl_freqs):
                    pts = np.empty((len(sl_freqs), 2), dtype=np.int32)
                    pts[:, 0] = np.clip(
                        px0 + ((sl_freqs - plot_lo_hz) / freq_span * pw).astype(int),
                        px0, px1
                    )
                    pts[:, 1] = np.clip(
                        py1 - ((sl_db - DB_MIN) / (DB_MAX - DB_MIN) * PLOT_H).astype(int),
                        py0, py1
                    )
                    cv2.polylines(cell, [pts.reshape(-1, 1, 2)], False, (0, 210, 80), 1)

            cv2.rectangle(cell, (px0, py0), (px1, py1), (60, 60, 60), 1)

        else:  # spectrogram
            if spec_buf and not is_stale:
                spec_mat = np.array(spec_buf, dtype=np.float32).T
                n_bins   = spec_mat.shape[0]
                bin_lo   = int(plot_lo_hz / nyquist * n_bins)
                bin_hi   = max(bin_lo + 1, int(plot_hi_hz / nyquist * n_bins))
                spec_mat = spec_mat[bin_lo:bin_hi, :]
                spec_img = cv2.resize(spec_mat, (pw, PLOT_H), interpolation=cv2.INTER_LINEAR)
                spec_img = np.flipud(spec_img)
                db_lo, db_hi = self._spectrogram_db_range(spec_mat)
                spec_norm    = np.clip((spec_img - db_lo) / (db_hi - db_lo) * 255,
                                       0, 255).astype(np.uint8)
                base, bands = self._monitor_palette()
                row_hz = palette.linear_row_hz(PLOT_H, plot_lo_hz, plot_hi_hz)
                cell[py0:py1, px0:px1] = palette.colourise(
                    spec_norm, base, bands, row_hz)
                self._draw_band_key(cell, bands, px0, py0, PLOT_H,
                                    plot_lo_hz, plot_hi_hz)
                if PLOT_H >= self.TIME_AXIS_MIN_PLOT_H:
                    # One column per FFT block (no overlap): what's on screen.
                    fft_size = int(self.config.get("monitoring._fft_size", 4096))
                    span_s = len(spec_buf) * fft_size / float(sample_rate or 1)
                    self._draw_time_axis(cell, px0, px1, py1, span_s)

            cv2.rectangle(cell, (px0, py0), (px1, py1), (60, 60, 60), 1)

        if is_stale:
            cv2.rectangle(cell, (px0, py0), (px1, py1), (30, 30, 30), -1)
            msg = "NO SIGNAL"
            (tw, th), _ = cv2.getTextSize(msg, cv2.FONT_HERSHEY_SIMPLEX, 0.7, 2)
            cv2.putText(cell, msg,
                        (px0 + (pw - tw) // 2, py0 + (PLOT_H + th) // 2),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.7, (60, 60, 60), 2)

        # ── Y-axis frequency labels ──────────────────────────────────────────
        plot_lo_khz   = plot_lo_hz / 1000
        plot_hi_khz   = plot_hi_hz / 1000
        freq_span_khz = plot_hi_khz - plot_lo_khz
        if freq_span_khz > 0:
            for fk in [round(v, 1) for v in np.linspace(plot_lo_khz, plot_hi_khz, 5)]:
                fy = int(py1 - ((fk - plot_lo_khz) / freq_span_khz) * PLOT_H)
                cv2.line(cell, (px0 - 3, fy), (px0, fy), (110, 110, 110), 1)
                txt = f"{fk:.0f}k" if fk == int(fk) else f"{fk:.1f}k"
                cv2.putText(cell, txt, (2, fy + 4),
                            cv2.FONT_HERSHEY_SIMPLEX, 0.28, (110, 110, 110), 1)

        # ── Peak meter (thin vertical bar, right of the plot) with peak hold ──
        # Skipped for 'spectrogram_compact', which exists specifically to not
        # spend any space on gain/level information.
        if DRAW_SIDE_METER:
            mx0 = px1 + 8
            mx1 = mx0 + METER_W
            my0, my1 = py0, py1
            mh = my1 - my0

            now  = time.time()
            hold = self.peak_hold_data.get(serial, {'value_db': DB_MIN, 'time': 0.0})
            if peak_db >= hold['value_db'] or (now - hold['time']) > PEAK_HOLD_DURATION:
                self.peak_hold_data[serial] = {'value_db': peak_db, 'time': now}
                hold_db = peak_db
            else:
                hold_db = hold['value_db']

            level_norm = max(0.0, min(1.0, (level_db - DB_MIN) / (DB_MAX - DB_MIN)))
            fill_h = int(level_norm * mh)
            bar_colour = (0, 50, 220) if level_norm > 0.85 else (0, 140, 230) if level_norm > 0.65 else (0, 200, 80)
            cv2.rectangle(cell, (mx0, my1 - fill_h), (mx1, my1), bar_colour, -1)
            cv2.rectangle(cell, (mx0, my0), (mx1, my1), (80, 80, 80), 1)

            hold_norm = max(0.0, min(1.0, (hold_db - DB_MIN) / (DB_MAX - DB_MIN)))
            hold_y = my1 - int(hold_norm * mh)
            cv2.line(cell, (mx0, hold_y), (mx1, hold_y), (255, 255, 255), 1)

            for db_tick in [DB_MIN, -60, -40, -20, -10, DB_MAX]:
                ty = my1 - int((db_tick - DB_MIN) / (DB_MAX - DB_MIN) * mh)
                cv2.line(cell, (mx1, ty), (mx1 + 3, ty), (100, 100, 100), 1)
                cv2.putText(cell, str(db_tick), (mx1 + 5, ty + 3),
                            cv2.FONT_HERSHEY_SIMPLEX, 0.24, (100, 100, 100), 1)

        return cell


    def _spectrogram_db_range(self, spec_db: np.ndarray) -> tuple[float, float]:
        """dBFS mapped to the darkest and brightest colour.
        monitoring.db_auto: the floor follows the room (10th percentile of
        what's on screen, so background noise sits just above black) and the
        top is 50 dB above it; otherwise monitoring.db_floor/db_ceiling
        (-80/0 dBFS, the old fixed scale)."""
        if self.config.get("monitoring.db_auto", False) and spec_db.size:
            lo = float(np.percentile(spec_db, 10)) - 3.0
            return lo, lo + 50.0
        try:
            lo = float(self.config.get("monitoring.db_floor", -80))
            hi = float(self.config.get("monitoring.db_ceiling", 0))
        except (TypeError, ValueError):
            return -80.0, 0.0
        if hi - lo < 10:
            hi = lo + 10
        return lo, hi

    _TILE_MODES = ('spectrogram', 'spectrum', 'waveform', 'history')

    STACK_KEY = "_stack"
    MAX_STACK = 8

    def _render_tile(self, key: str, args) -> bytes | None:
        """Per-AudioMoth plots for the page to lay out (it draws the label
        and meter, from audio_levels). /video_feed/<serial>: that unit's
        plot alone. /video_feed/_stack?serials=A,B,..: those units' plots
        stacked top to bottom in that order, each h px tall, so a page shows
        every tile from one connection (browsers open at most 6 per host).
        args (query string): w, h in px; hs / ws = a height / width per
        serial (comma lists, for cards of different sizes, so each is drawn
        1:1 on screen; missing or bad entries use h / w; narrower plots are
        padded on the right to the widest);
        mode (else monitoring.plot_mode, spectrogram where that isn't a
        single-plot mode)."""
        def px(name, default, lo, hi):
            try:
                return max(lo, min(hi, int(args.get(name, default))))
            except (TypeError, ValueError):
                return default
        w = px("w", 640, 160, 1600)
        h = px("h", 200, 60, 900)
        mode = args.get("mode") or self.config.get("monitoring.plot_mode", "spectrogram")
        if mode not in self._TILE_MODES:
            mode = "spectrogram"
        if key == self.STACK_KEY:
            serials = [x for x in str(args.get("serials", "")).split(",") if x]
            serials = serials[:self.MAX_STACK]
            if not serials:
                return None
        else:
            serials = [key]
        def per_serial(name, default, lo, hi):
            out = [default] * len(serials)
            for i, raw in enumerate(str(args.get(name, "")).split(",")[:len(serials)]):
                try:
                    out[i] = max(lo, min(hi, int(raw)))
                except (TypeError, ValueError):
                    pass
            return out
        # Up to a full screen (a card's fullscreen view).
        heights = per_serial("hs", h, 60, 1400)
        widths = per_serial("ws", w, 160, 2400)
        try:
            cells = [self._tile_array(sn, ww, hh, mode)
                     for sn, ww, hh in zip(serials, widths, heights)]
            full = max(widths)
            cells = [c if c.shape[1] == full else
                     np.pad(c, ((0, 0), (0, full - c.shape[1]), (0, 0)))
                     for c in cells]
        except Exception as e:
            self.logger.error(f"Tile render error ({key}): {e}")
            return None
        _, jpeg = cv2.imencode('.jpg', np.vstack(cells),
                               [cv2.IMWRITE_JPEG_QUALITY, 80])
        return jpeg.tobytes()

    def _tile_array(self, serial: str, w: int, h: int, mode: str) -> np.ndarray:
        with self.monitor_data_lock:
            data = self.monitor_data.get(serial)
            data = dict(data) if data else None
        if data is None:
            cell = np.zeros((h, w, 3), dtype=np.uint8)
            msg = ("Not monitored" if serial in self._monitor_off()
                   else "Waiting for data...")
            cv2.putText(cell, msg, (12, h // 2), cv2.FONT_HERSHEY_SIMPLEX,
                        0.5, (120, 120, 120), 1)
            return cell
        return self._render_cell(
            w, h, serial, data, mode,
            self.config.get("monitoring.freq_range", "band"),
            self.config.get("audiomoth.sample_rate", 192000), bare=True)

    def _monitor_off(self) -> set[str]:
        """AudioMoths the live monitor leaves alone (monitoring.off: a list of
        serials): no monitor recorder, no tile data, no levels. Recording is
        unaffected. For an input with nothing plugged in (rack panel)."""
        off = self.config.get("monitoring.off") or []
        return {str(x) for x in off} if isinstance(off, (list, tuple)) else set()

    # -----------------------------------------------------------------------
    # Frame composer
    # -----------------------------------------------------------------------

    def _render_monitor_frame(self, mode: str = 'spectrogram',
                              freq_range: str = 'band',
                              layout: str = 'stacked') -> bytes | None:
        """Compose a JPEG frame for all connected audiomoths.

        mode:       'spectrogram' | 'spectrogram_compact' | 'spectrum' | 'peaks' |
                    'waveform' | 'history' | 'band_power'
        freq_range: 'band' | 'full'  (only used by spectrogram/spectrum/spectrogram_compact)
        layout:     'stacked' | 'grid'  (grid = 2-column when n > 1)
        """
        try:
            with self.monitor_data_lock:
                data_snapshot = dict(self.monitor_data)

            if mode == 'compact_peaks':
                return self._render_compact_peaks_frame()

            sample_rate = self.config.get("audiomoth.sample_rate", 192000)
            WIDTH = 800
            ROW_H = {'peaks': 90, 'waveform': 120, 'history': 120,
                     'band_power': 130, 'spectrogram_compact': 200}.get(mode, 315)

            if not data_snapshot:
                frame = np.zeros((200, WIDTH, 3), dtype=np.uint8)
                cv2.putText(frame, "Waiting for audiomoth data...",
                            (15, 110), cv2.FONT_HERSHEY_SIMPLEX, 0.8, (140, 140, 140), 1)
                _, jpeg = cv2.imencode('.jpg', frame)
                return jpeg.tobytes()

            serials = list(data_snapshot.keys())
            n = len(serials)

            use_grid = layout == 'grid' and n > 1
            cols = 2 if use_grid else 1
            rows = (n + cols - 1) // cols
            cell_w = WIDTH // cols
            cell_h = ROW_H

            frame = np.zeros((rows * cell_h, WIDTH, 3), dtype=np.uint8)

            for i, serial in enumerate(serials):
                col = i % cols
                row = i // cols
                x0  = col * cell_w
                y0  = row * cell_h
                cell = self._render_cell(cell_w, cell_h, serial, data_snapshot[serial],
                                         mode, freq_range, sample_rate)
                frame[y0:y0 + cell_h, x0:x0 + cell_w] = cell

                # Separator lines
                if use_grid:
                    cv2.rectangle(frame, (x0, y0), (x0 + cell_w - 1, y0 + cell_h - 1),
                                  (55, 55, 55), 1)
                elif i < n - 1:
                    cv2.line(frame, (0, y0 + cell_h - 1), (WIDTH, y0 + cell_h - 1),
                             (55, 55, 55), 1)

            _, jpeg = cv2.imencode('.jpg', frame, [cv2.IMWRITE_JPEG_QUALITY, 80])
            return jpeg.tobytes()

        except Exception as e:
            self.logger.error(f"Frame render error: {e}")
            return None


    def _render_compact_peaks_frame(self) -> bytes | None:
        """Narrow vertical strip: one square vertical peak meter per AudioMoth,
        sorted alphabetically by label.  Always 120 px wide."""
        try:
            with self.monitor_data_lock:
                data_snapshot = dict(self.monitor_data)

            CELL_W     = 120
            LABEL_H    = 20
            BAR_PAD    = 10
            BAR_W      = CELL_W - 2 * BAR_PAD   # 100 px
            BAR_H      = BAR_W                   # 100 px — square
            SCALE_H    = 14
            CELL_H     = LABEL_H + BAR_H + SCALE_H + BAR_PAD  # 144 px

            DB_MIN, DB_MAX     = -80, 0
            PEAK_HOLD_DURATION = float(self.config.get("monitoring.peak_hold_s", 2.0))

            if not data_snapshot:
                frame = np.zeros((200, CELL_W, 3), dtype=np.uint8)
                cv2.putText(frame, "No signal", (8, 100),
                            cv2.FONT_HERSHEY_SIMPLEX, 0.4, (80, 80, 80), 1)
                _, jpeg = cv2.imencode('.jpg', frame)
                return jpeg.tobytes()

            serials = sorted(data_snapshot.keys(),
                             key=lambda s: self._label_for(s).lower())
            n       = len(serials)
            frame   = np.zeros((n * CELL_H, CELL_W, 3), dtype=np.uint8)
            now     = time.time()

            for i, serial in enumerate(serials):
                data     = data_snapshot[serial]
                y0       = i * CELL_H
                level_db = data.get('level_db', DB_MIN)
                peak_db  = data.get('peak_db',  DB_MIN)
                is_stale = (now - data.get('timestamp', 0)) > 0.5
                label    = self._label_for(serial)
                if tag := self._input_tag(serial):
                    label = f"{label} {tag}"

                # ── Label ─────────────────────────────────────────────────
                (tw, _), _ = cv2.getTextSize(
                    label, cv2.FONT_HERSHEY_SIMPLEX, 0.38, 1)
                cv2.putText(frame, label,
                            (max(2, (CELL_W - tw) // 2), y0 + 14),
                            cv2.FONT_HERSHEY_SIMPLEX, 0.38,
                            (80, 80, 80) if is_stale else (210, 210, 210), 1)

                # ── Bar ───────────────────────────────────────────────────
                bx0 = BAR_PAD;  bx1 = bx0 + BAR_W
                by0 = y0 + LABEL_H;  by1 = by0 + BAR_H
                cv2.rectangle(frame, (bx0, by0), (bx1, by1), (18, 18, 18), -1)

                if not is_stale:
                    lvl_norm = max(0.0, min(1.0,
                        (level_db - DB_MIN) / (DB_MAX - DB_MIN)))
                    bar_top  = by1 - int(lvl_norm * BAR_H)
                    bar_col  = (
                        (30, 30, 210) if level_db > -6   else   # red
                        (20, 160, 210) if level_db > -20 else   # amber
                        (20, 180, 80)                           # green
                    )
                    cv2.rectangle(frame, (bx0, bar_top), (bx1, by1), bar_col, -1)

                    # Peak hold line
                    hold = self.peak_hold_data.get(
                        serial, {'value_db': DB_MIN, 'time': 0.0})
                    if peak_db >= hold['value_db'] or \
                            (now - hold['time']) > PEAK_HOLD_DURATION:
                        self.peak_hold_data[serial] = {
                            'value_db': peak_db, 'time': now}
                        hold_db = peak_db
                    else:
                        hold_db = hold['value_db']
                    hold_norm = max(0.0, min(1.0,
                        (hold_db - DB_MIN) / (DB_MAX - DB_MIN)))
                    hold_y = by1 - int(hold_norm * BAR_H)
                    cv2.line(frame, (bx0, hold_y), (bx1, hold_y),
                             (220, 220, 220), 2)
                else:
                    msg = "NO SIG"
                    (tw, th), _ = cv2.getTextSize(
                        msg, cv2.FONT_HERSHEY_SIMPLEX, 0.35, 1)
                    cv2.putText(frame, msg,
                                (bx0 + (BAR_W - tw) // 2,
                                 by0 + (BAR_H + th) // 2),
                                cv2.FONT_HERSHEY_SIMPLEX, 0.35,
                                (55, 55, 55), 1)

                cv2.rectangle(frame, (bx0, by0), (bx1, by1), (60, 60, 60), 1)

                # ── dB readout ────────────────────────────────────────────
                db_str = f"{level_db:.0f} dBFS" if not is_stale else "—"
                (tw, _), _ = cv2.getTextSize(
                    db_str, cv2.FONT_HERSHEY_SIMPLEX, 0.32, 1)
                cv2.putText(frame, db_str,
                            (bx0 + (BAR_W - tw) // 2, by1 + SCALE_H - 2),
                            cv2.FONT_HERSHEY_SIMPLEX, 0.32,
                            (100, 100, 100), 1)

                if i < n - 1:
                    cv2.line(frame,
                             (0, y0 + CELL_H - 1), (CELL_W, y0 + CELL_H - 1),
                             (40, 40, 40), 1)

            _, jpeg = cv2.imencode('.jpg', frame,
                                   [cv2.IMWRITE_JPEG_QUALITY, 85])
            return jpeg.tobytes()

        except Exception as e:
            self.logger.error(f"Compact peaks render error: {e}")
            return None


    def _generate_peak_frames(self):
        """MJPEG generator for the compact peak strip — always compact_peaks."""
        while not self.should_stop_monitoring_stream:
            frame = self._render_compact_peaks_frame()
            if frame is not None:
                yield (
                    b"--frame\r\n"
                    b"Content-Type: image/jpeg\r\n\r\n" +
                    frame +
                    b"\r\n"
                )
            time.sleep(0.1)


    def _next_monitor_frame(self):
        """render_fn for MJPEGStreamServer. Mode, range, and layout are read
        from config on each call so changes take effect immediately after a
        config save without reconnecting."""
        mode       = self.config.get("monitoring.plot_mode",  "spectrogram")
        freq_range = self.config.get("monitoring.freq_range", "band")
        layout     = self.config.get("monitoring.layout",     "stacked")
        return self._render_monitor_frame(mode, freq_range, layout)


    def start_streaming(self) -> bool:
        """Start the MJPEG monitoring stream for all connected audiomoths."""
        try:
            # The monitor stream keeps a second soundcard recorder open on
            # every AudioMoth for the whole module lifetime. `monitoring.enabled`
            # (default true) turns it off entirely -- for deployments that don't
            # need the live view, and for A/V-sync bench tests isolating the
            # first-record() priming cost (see
            # plans/audio-video-sync-residual-validation.md).
            if not self.config.get("monitoring.enabled", True):
                self.logger.info(
                    "Monitoring stream disabled (monitoring.enabled = false)")
                return False

            if self.is_streaming:
                self.logger.warning("Monitoring stream already running")
                return False

            if not self.audiomoths:
                self.logger.warning("No audiomoths found, cannot start monitoring stream")
                return False

            port = self.config.get("monitoring._port", 8081)
            self.should_stop_monitoring_stream = False

            # One monitor thread per audiomoth
            self.monitor_threads = []
            off = self._monitor_off()
            for serial, mic_id in self.audiomoths.items():
                if serial in off:
                    self.logger.info(f"Monitor off for audiomoth {serial} (monitoring.off)")
                    continue
                t = threading.Thread(
                    target=self._monitor_audiomoth,
                    args=(serial, mic_id),
                    daemon=True,
                    name=f"monitor-{serial}"
                )
                self.monitor_threads.append(t)
                t.start()

            levels_hz = float(self.config.get("monitoring.levels_hz", 2.0) or 0)
            if levels_hz > 0:
                t = threading.Thread(target=self._publish_levels,
                                     args=(1.0 / levels_hz,), daemon=True,
                                     name="audio-levels")
                self.monitor_threads.append(t)
                t.start()

            self.is_streaming = self.monitor_stream.start(port)
            if self.is_streaming:
                self.logger.info(f"Monitoring stream started — http://{getattr(self.network, 'ip', '?')}:{port}/video_feed")

                if hasattr(self, 'communication') and self.communication and self.communication.controller_ip:
                    self.communication.send_status({
                        'type': 'streaming_started',
                        'port': port,
                        'status': 'success',
                    })

            return self.is_streaming

        except Exception as e:
            self.logger.error(f"Error starting monitoring stream: {e}")
            return False


    def stop_streaming(self) -> bool:
        """Stop the MJPEG monitoring stream."""
        try:
            if not self.is_streaming:
                return False

            self.should_stop_monitoring_stream = True

            # Stop monitor threads (each will exit after its current record() call, ~21ms)
            for t in self.monitor_threads:
                t.join(timeout=3)
            self.monitor_threads = []

            self.monitor_stream.stop()

            self.is_streaming = False
            self.logger.info("Monitoring stream stopped")
            return True

        except Exception as e:
            self.logger.error(f"Error stopping monitoring stream: {e}")
            return False


    """Module lifecycle"""

    def configure_module_special(self, updated_keys=None):
        if updated_keys is None:
            return
        # React to a monitoring.enabled toggle without a restart.
        if "monitoring.enabled" in updated_keys:
            want = self.config.get("monitoring.enabled", True)
            if want and not self.is_streaming:
                self.start_streaming()
            elif not want and self.is_streaming:
                self.stop_streaming()
        elif "monitoring.off" in updated_keys and self.is_streaming:
            # Which AudioMoths have a monitor recorder: reopen them.
            self.stop_streaming()
            self.start_streaming()
        if any(k.startswith("sync_pulse.") for k in updated_keys):
            self._sync_buzzer_boot_config()
        # Release the sync rig's GPIO lines when its config changes (rebuilt
        # lazily on the next sync command); not mid-pulse-train.
        if (any(k.startswith("sync_pulse.") for k in updated_keys)
                and self._sync_pulser is not None
                and self._sync_lock.acquire(blocking=False)):
            try:
                self._sync_pulser.close()
                self._sync_pulser = None
            finally:
                self._sync_lock.release()
        audiomoth_keys = {k for k in updated_keys
                          if k.startswith("audiomoth.") or k == "audiomoth_settings"}
        if not audiomoth_keys:
            return
        # Gain-only change (module-wide and/or per-device) while streaming:
        # use the non-disruptive update.
        if audiomoth_keys <= {"audiomoth.gain", "audiomoth_settings"} and self.is_streaming:
            self.update_gain()
            if "audiomoth_settings" in audiomoth_keys:
                self._apply_inputs()  # a changed input (skipped mid-recording)
        else:
            self.configure_audiomoth()
            # Sample rate change re-enumerates the USB device with a new name,
            # so refresh stored IDs immediately after reconfiguration.
            self._find_audiomoths()


    def get_latest_recording(self):
        return self.latest_recording


    def when_controller_discovered(self, controller_ip: str, controller_port: int):
        super().when_controller_discovered(controller_ip, controller_port)


    def start(self) -> bool:
        """Start the audiomoth module."""
        try:
            if not super().start():
                return False
            self._sync_buzzer_boot_config()
            self._match_sample_rate()  # before streaming opens the devices
            self._apply_inputs()
            self._input_watch_stop.clear()
            threading.Thread(target=self._input_watch, daemon=True,
                             name="audiomoth-inputs").start()
            self.start_streaming()
            return True
        except Exception as e:
            self.logger.error(f"Error starting module: {e}")
            return False


    def stop(self) -> bool:
        """Stop the module and cleanup."""
        try:
            self._input_watch_stop.set()
            if self.is_streaming:
                self.stop_streaming()
            return super().stop()
        except Exception as e:
            self.logger.error(f"Error stopping module: {e}")
            return False


def stream_latency_line(recorder, samples_returned: int) -> str | None:
    """One `LAT` sidecar line: PipeWire's own age of the next sample it hasn't
    handed over, for a candidate per-recording audio anchor
    (plans/audio-video-sync-residual-validation.md, "Proposed anchor").

    `LAT <index> <t_before> <t_after> <latency_us>`: sample `<index>` (counted
    from the stream's first sample) was captured `latency_us` before the
    query, which ran between the two wall times. `<index>` adds the samples
    soundcard has fetched but is still holding for the next record() call
    (`_pending_chunk`), since PipeWire counts those as read. Five fields, so
    parse_mic_sidecar and the other sidecar readers skip the line. None if
    the backend has no latency (not PulseAudio) or the query fails."""
    try:
        pending = getattr(recorder, "_pending_chunk", None)
        channels = int(getattr(recorder, "channels", 1) or 1)
        held = int(pending.shape[0] // channels) if pending is not None else 0
        t0 = time.time()
        latency_s = recorder.latency
        t1 = time.time()
    except Exception:
        return None
    return f"LAT {samples_returned + held} {t0:.6f} {t1:.6f} {latency_s * 1e6:.0f}\n"


def main():
    audiomoth = AudiomothModule()
    audiomoth.start()

    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        print("\nShutting down...")
        audiomoth.stop()

if __name__ == '__main__':
    main()
