#!/usr/bin/env python3
"""
SAVIOUR System - TTL Module

This class extends the base Module class to handle TTL-specific functionality.

Assumes input pins are normally high and go low when triggered.

Author: Andrew SG
Created: 23/05/2025
"""

import atexit  # Add GPIO cleanup at module level
import collections
import hashlib
import json
import os
import random
import signal
import sys
import threading
import time
from dataclasses import dataclass
from enum import Enum

import cv2
import gpiozero
import numpy as np

# Import SAVIOUR dependencies
sys.path.append(os.path.dirname(os.path.dirname(os.path.dirname(__file__))))
from modules.mjpeg_stream import MJPEGStreamServer
from modules.module import Module, check
from shared import session_protocol, ttl_application

sys.path.append(os.path.dirname(__file__))
import led_strip  # noqa: E402 -- sibling file, after the path setup (as dmx_lighting)


# Global GPIO cleanup function
def cleanup_gpio():
    """Clean up all GPIO resources"""
    try:
        gpiozero.Device.pin_factory.close()
    except:  # noqa: E722 -- atexit cleanup must never raise
        pass

# Register cleanup function
atexit.register(cleanup_gpio)

# Handle signals for cleanup
def signal_handler(signum, frame):
    cleanup_gpio()
    sys.exit(0)

signal.signal(signal.SIGINT, signal_handler)
signal.signal(signal.SIGTERM, signal_handler)

class TTLValue(Enum):
    LOW = 0
    HIGH = 1


@dataclass
class TTLEvent:
    """Class for representing a TTL event"""
    timestamp_ns: int
    pin_number: int
    pin_mode: str
    event: str
    pin_description: str = ""


def _use_name(pin_config: dict) -> str:
    """What the pin is used for, as the TTL card names it ("Protocol output",
    "Sync line", ...); the raw mode when it's unknown."""
    role = ttl_application.pin_role(pin_config)
    spec = ttl_application.ROLES.get(role)
    return spec["label"] if spec else str(pin_config.get("mode", "?"))


class TTLModule(Module):
    # pulse_pin() blocks the command-dispatch thread for the pulse duration
    # so it can report real onset/offset timestamps synchronously (no ZMQ
    # ack-correlation mechanism exists to do this async -- see CLAUDE.md
    # "No correlation IDs on ZMQ commands"). Capped so a bad caller-supplied
    # duration can't stall the module's command handling for long.
    _MAX_PULSE_MS = 2000.0

    def __init__(self, module_type="ttl"):
        # Call the parent class constructor first
        super().__init__(module_type)

        # Load TTL Config
        self.config.load_module_config("ttl_config.json")

        # TTL specific variables
        self._ttl_file_handle = None # The open .csv file for storing events
        # Guards open/close/write on _ttl_file_handle. Without this, an input
        # edge or generator pulse landing in the window between closing one
        # segment's CSV and opening the next (_start_next_recording_segment)
        # races _write_ttl_event's `if self._ttl_file_handle:` check -- best
        # case the event is silently dropped (handle is legitimately None),
        # worst case the handle gets closed out from under an in-flight
        # write. RLock (not Lock) because _start_next_recording_segment holds
        # it across its own calls into _close_ttl_event_file/_open_ttl_file.
        self._ttl_file_lock = threading.RLock()

        # Initialize GPIO
        self.output_pins = []
        self.input_pins = []

        # Pin type tracking
        self.pin_configs = {}  # Store pin configurations
        self.experiment_clock_pins = []  # Pins configured as experiment clock
        self.pseudorandom_pins = []  # Pins configured as pseudorandom
        self.interval_pulse_pins = []  # Pins configured as interval_pulse
        self.experiment_start_pins = []  # Pins configured as experiment_start
        # Active for the whole recording (on at start, off at stop).
        self.experiment_marker_pins = []
        self._markers_on: set[int] = set()
        self.scheduled_pins = []  # Pins driven by the session's protocol
        self.generator_threads = {}  # Store generator threads

        # Session protocol runner (plans/session-protocol.md, phase 1)
        self._protocol_thread = None
        self._protocol_stop = threading.Event()
        self._protocol_status = {"running": False}
        self._protocol_error = None

        # LED strips (plans/ttl-led-strip.md): name -> led_strip.LedStrip, and
        # why a configured strip isn't open. Their CSV rotates with the TTL one.
        self.led_strips: dict = {}
        self._led_strip_errors: dict[str, str] = {}
        self._led_file_handle = None
        self.current_led_filename = None
        self._led_test_stop = threading.Event()
        self._led_test_thread = None

        # Rolling pin state buffers: {pin_number: deque of bool (True = electrical HIGH)}
        # Must be initialised before assign_pins() which populates them
        self.MONITOR_COLS = 500   # samples; at 25 Hz ≈ 20 s of history
        self.MONITOR_HZ   = 25
        self.pin_state_buffers = {}
        self.pin_state_lock = threading.Lock()
        # LED strips on the monitor stream: per strip, MONITOR_COLS samples
        # of (BGR display colour or None when off, lit fraction).
        self.led_state_buffers = {}

        # Assign pins from config
        self.assign_pins()
        self._open_led_strips()

        # State flags (matching camera module pattern)
        self.is_recording = False
        self.is_streaming = False

        # Per-pin test state: {pin_number: threading.Event (stop flag)}
        self._pin_test_stop_flags: dict = {}

        # Monitoring stream state
        self.monitor_stream = MJPEGStreamServer(
            render_fn=self._render_monitor_frame,
            # /video_feed/fit?w=&h=: the same picture drawn at a dashboard
            # card's size, so its text isn't scaled down to nothing.
            render_key_fn=self._render_monitor_key,
            interval=0.05,
            logger=self.logger,
            name="TTL",
        )
        self.should_stop_monitoring = False
        self.monitor_sample_thread = None

        # Set up TTL-specific callbacks for the command handler
        self.ttl_commands = {
            "test_pin": self.test_pin,
            "hold_pin": self.hold_pin,
            "pulse_pin": self.pulse_pin,
            "protocol_status": self.protocol_status,
            "validate_protocol": self.validate_protocol,
            "test_protocol": self.test_protocol,
            "stop_protocol_test": self.stop_protocol_test,
            "test_led_strip": self.test_led_strip,
            "stop_led_test": self.stop_led_test,
            "led_strip_status": self.led_strip_status,
        }
        self.command.set_commands(self.ttl_commands) # Append new TTL callbacks

        self.logger.info(f"Initialized TTL module with {len(self.input_pins)} input pins and {len(self.output_pins)} output pins")


    # def handle_command(self, command: str, **kwargs):
    #     return self.command.handle_command(command, **kwargs)


    # _start_recording() removed — superseded by _start_new_recording() which is
    # called by the Recording base class via facade.start_new_recording().


    def _get_ttl_filename(self) -> str:
        """Build the CSV filename for the current recording segment."""
        strtime = self.facade.get_utc_time(self.facade.get_segment_start_time())
        return f"{self.facade.get_filename_prefix()}_({self.facade.get_segment_id()}_{strtime}).csv"


    def _start_new_recording(self):
        """Open the initial TTL events CSV and start monitoring all pins."""
        # Cancel any in-progress pin tests before starting a real recording
        self._stop_all_pin_tests()
        self._stop_led_test()
        if self._protocol_test_running():
            self.logger.info("Stopping the protocol test: a recording is starting")
            self._stop_protocol()

        # Stop any stale generators left from a previous recording that was not
        # cleanly stopped (e.g. controller disconnect).  _stop_pin_generators
        # sets is_recording=False, so we must re-set it True afterwards.
        if self.generator_threads:
            self._stop_pin_generators()

        # Set before starting generator threads so their while-loops don't exit immediately.
        # The base Recording class sets recording.is_recording=True only after this method
        # returns, but the workers need to see the flag as True when they first check it.
        # Expand the session protocol before anything starts: an invalid one
        # refuses the recording (with the reasons) rather than running part of
        # a protocol or none of it while the session looks healthy.
        expansion = self._expand_protocol()
        if expansion is not None and not expansion.ok:
            message = "TTL protocol invalid: " + "; ".join(expansion.errors[:5])
            self.logger.error(message)
            self.facade.send_status({"type": "recording_start_failed",
                                     "error": message, "reason": "ttl_protocol"})
            return False

        self.is_recording = True

        filename = self._get_ttl_filename()
        self.current_ttl_events_filename = filename
        self.facade.add_session_file(filename)
        self._open_ttl_file(filename)
        # Inputs first, so an input jumpered to (or wired downstream of) an
        # output sees the first generated edges: on the rig the protocol's
        # t = 0 edge was missed on the loopback input when inputs came last.
        self._start_recording_all_input_pins()
        self._start_pin_generators()
        if expansion is not None:
            self._start_protocol(expansion, filename)


    def _start_next_recording_segment(self):
        """Stage and close the current CSV, then open a new one for the next segment.

        Input pin callbacks and generators keep running across segments — no
        restart needed. Holds _ttl_file_lock across the whole close+reopen
        (not just each call individually -- RLock lets the same thread
        re-enter it) so a concurrent _write_ttl_event either completes
        before this starts or blocks until the new file is open and lands
        there, rather than falling into the gap between the two calls.
        """
        with self._ttl_file_lock:
            self.facade.stage_file_for_export(self.current_ttl_events_filename)
            led_file = getattr(self, "_led_file_handle", None) and self.current_led_filename
            self._close_ttl_event_file()
            if led_file:
                self.facade.stage_file_for_export(led_file)

            filename = self._get_ttl_filename()
            self.current_ttl_events_filename = filename
            self.facade.add_session_file(filename)
            self._open_ttl_file(filename)


    def configure_module_special(self, updated_keys: list):
        """Re-assign pins and refresh the MJPEG stream buffers when TTL config changes."""
        if any(k.startswith("ttl.") for k in updated_keys):
            self.logger.info("TTL config changed — re-assigning pins")
            self.assign_pins()
            self._open_led_strips()


    @check()
    def _check_ttl_application(self) -> tuple[bool, str]:
        """The pins' uses make sense (at most one sync line, a known sync
        system). plans/ttl-applications-ephys-sync.md"""
        ttl_cfg = self.config.get("ttl", {}) or {}
        problems = ttl_application.validate(ttl_cfg)
        app = ttl_application.label(ttl_application.application_of(ttl_cfg))
        if problems:
            return False, f"{app}: " + "; ".join(problems)
        return True, f"{app} lines OK"

    def _check_recording_alive(self) -> tuple[bool, str | None]:
        """Fail if a pin generator (experiment_clock/pseudorandom/interval_pulse)
        thread has died mid-recording. Each generator worker sets its own pin
        inactive and exits on an unhandled exception (see e.g.
        _experiment_clock_worker's finally block) -- the Thread object then
        just sits in generator_threads looking "started" with nothing else
        noticing it stopped producing pulses. Input-only recordings (no
        generator pins configured) have nothing to check here; RFID/TTL
        input edges have no equivalent liveness signal (see CLAUDE.md).

        A finite-repeat_count interval_pulse pin (repeat_count > 0 -- any
        bounded burst) or an experiment_start pin (always exactly one pulse)
        is *supposed* to finish and exit once it's delivered its configured
        pulses -- see _interval_pulse_worker's own break condition (which
        experiment_start also runs, with repeat_count hardcoded to 1). That's
        a successful terminal state, not a crash, so both are excluded here;
        only an unexpectedly-dead thread (experiment_clock/pseudorandom,
        which are infinite for the life of the recording, or an
        interval_pulse pin configured to run until the recording stops --
        repeat_count == 0) counts as a fault.
        """
        if not self.is_recording:
            return True, None
        if self._protocol_error:
            return False, f"TTL protocol runner failed: {self._protocol_error}"
        dead = []
        for pn, t in self.generator_threads.items():
            if t.is_alive():
                continue
            cfg = self.pin_configs.get(pn, {})
            mode = cfg.get("mode")
            repeat_count = int(cfg.get("repeat_count", 0) or 0)
            if mode == "experiment_start":
                continue  # always exactly one pulse -- not a fault
            if mode == "interval_pulse" and repeat_count > 0:
                continue  # expected to have finished -- not a fault
            dead.append(pn)
        if dead:
            return False, f"TTL generator thread(s) died: pin(s) {dead}"
        return True, None


    HOLD_PIN_MAX_S = 60.0

    def hold_pin(self, pin: int, on: bool = True, max_s: float = HOLD_PIN_MAX_S) -> dict:
        """Plain line test: drive an output pin to its active level (or back
        to rest with on=False), whatever its mode. Released by itself after
        *max_s* (at most 60 s) so a forgotten test can't leave it on. Not
        while recording; it cancels any other test on the pin."""
        pin_number = int(pin)
        pin_obj = next((p for p in self.output_pins if p.pin.number == pin_number), None)
        if pin_obj is None:
            return {"result": "error",
                    "message": f"Pin {pin_number} is not an output pin"}
        if self.is_recording:
            return {"result": "error",
                    "message": "Lines can't be tested while recording"}
        refused = self._scheduled_pin_refusal(pin_number)
        if refused:
            return refused
        existing = self._pin_test_stop_flags.pop(pin_number, None)
        if existing is not None:
            existing.set()
        if not on:
            self._set_output_inactive(pin_obj)
            self.logger.info(f"hold_pin: GPIO {pin_number} released")
            return {"result": "success", "message": f"GPIO {pin_number} off"}
        hold_s = max(0.1, min(float(max_s), self.HOLD_PIN_MAX_S))
        stop = threading.Event()
        self._pin_test_stop_flags[pin_number] = stop

        def _hold():
            self.logger.info(f"hold_pin: GPIO {pin_number} on (up to {hold_s:g} s)")
            try:
                self._set_output_active(pin_obj)
                stop.wait(hold_s)
            finally:
                self._set_output_inactive(pin_obj)
                if self._pin_test_stop_flags.get(pin_number) is stop:
                    self._pin_test_stop_flags.pop(pin_number, None)
                self.logger.info(f"hold_pin: GPIO {pin_number} off")

        threading.Thread(target=_hold, daemon=True, name=f"hold-pin-{pin_number}").start()
        return {"result": "success",
                "message": f"GPIO {pin_number} on for up to {hold_s:g} s"}

    def test_pin(self, pin: int, duration: float = 5.0) -> dict:
        """Run a mode-faithful test on an output pin for *duration* seconds.

        - experiment_clock: runs the configured clock (period/duty_cycle)
        - pseudorandom: runs the configured random pulse train (min/max interval, pulse_duration)
        - interval_pulse: runs the configured onset-to-onset pulse train
          (interval/pulse_duration/repeat_count)
        - experiment_start: fires the configured single delayed pulse once
          (delay_s/pulse_duration_s)
        - other output: falls back to a 2 Hz square wave

        Useful for validating that a signal can be seen on downstream hardware
        without starting a full recording session.
        """
        pin_number = int(pin)
        duration = float(duration)

        if pin_number not in self.pin_configs:
            return {"result": "error", "message": f"Pin {pin_number} is not configured"}

        pin_obj = next((p for p in self.output_pins if p.pin.number == pin_number), None)
        if pin_obj is None:
            return {
                "result": "error",
                "message": f"Pin {pin_number} is not an output pin — cannot drive a test pulse",
            }
        refused = self._scheduled_pin_refusal(pin_number)
        if refused:
            return refused

        # Cancel any in-progress test on this pin
        existing = self._pin_test_stop_flags.pop(pin_number, None)
        if existing is not None:
            existing.set()

        stop_event = threading.Event()
        self._pin_test_stop_flags[pin_number] = stop_event
        pin_config = self.pin_configs.get(pin_number, {})
        mode = pin_config.get("mode", "")

        if mode == "experiment_clock":
            duty_cycle = float(pin_config.get("duty_cycle", 0.5))
            period = float(pin_config.get("period", 1.0))
            high_time = period * duty_cycle
            low_time = period * (1.0 - duty_cycle)

            def _run_test(p, stop, dur):
                self.logger.info(f"test_pin: experiment_clock on GPIO {pin_number} "
                                 f"period={period}s duty={duty_cycle} for {dur}s")
                try:
                    deadline = time.monotonic() + dur
                    while time.monotonic() < deadline and not stop.is_set():
                        self._set_output_active(p)
                        if stop.wait(min(high_time, deadline - time.monotonic())):
                            break
                        self._set_output_inactive(p)
                        if stop.wait(min(low_time, max(0.0, deadline - time.monotonic()))):
                            break
                finally:
                    self._set_output_inactive(p)
                    self._pin_test_stop_flags.pop(pin_number, None)
                    self.logger.info(f"test_pin: finished on GPIO {pin_number}")

        elif mode == "pseudorandom":
            min_interval = float(pin_config.get("min_interval", 1.0))
            max_interval = float(pin_config.get("max_interval", 10.0))
            pulse_duration = float(pin_config.get("pulse_duration", 0.01))

            def _run_test(p, stop, dur):
                self.logger.info(f"test_pin: pseudorandom on GPIO {pin_number} "
                                 f"min={min_interval}s max={max_interval}s pulse={pulse_duration}s for {dur}s")
                try:
                    deadline = time.monotonic() + dur
                    while time.monotonic() < deadline and not stop.is_set():
                        interval = random.uniform(min_interval, max_interval)
                        if stop.wait(min(interval, max(0.0, deadline - time.monotonic()))):
                            break
                        if time.monotonic() >= deadline:
                            break
                        self._set_output_active(p)
                        if stop.wait(min(pulse_duration, max(0.0, deadline - time.monotonic()))):
                            break
                        self._set_output_inactive(p)
                finally:
                    self._set_output_inactive(p)
                    self._pin_test_stop_flags.pop(pin_number, None)
                    self.logger.info(f"test_pin: finished on GPIO {pin_number}")

        elif mode == "interval_pulse":
            interval_s = float(pin_config.get("interval_s", 2.0))
            pulse_duration_s = float(pin_config.get("pulse_duration_s", 0.02))
            repeat_count = int(pin_config.get("repeat_count", 0))

            def _run_test(p, stop, dur):
                self.logger.info(f"test_pin: interval_pulse on GPIO {pin_number} "
                                 f"interval={interval_s}s pulse={pulse_duration_s}s "
                                 f"repeat={repeat_count or '∞'} for {dur}s")
                try:
                    deadline = time.monotonic() + dur
                    delivered = 0
                    next_fire = time.monotonic() + interval_s
                    while time.monotonic() < deadline and not stop.is_set():
                        if repeat_count > 0 and delivered >= repeat_count:
                            break
                        wait = next_fire - time.monotonic()
                        if wait > 0 and stop.wait(min(wait, max(0.0, deadline - time.monotonic()))):
                            break
                        if time.monotonic() >= deadline or stop.is_set():
                            break
                        self._set_output_active(p)
                        stop.wait(min(pulse_duration_s, max(0.0, deadline - time.monotonic())))
                        self._set_output_inactive(p)
                        delivered += 1
                        next_fire += interval_s
                finally:
                    self._set_output_inactive(p)
                    self._pin_test_stop_flags.pop(pin_number, None)
                    self.logger.info(f"test_pin: finished on GPIO {pin_number}")

        elif mode == "experiment_marker":
            def _run_test(p, stop, dur):
                self.logger.info(
                    f"test_pin: experiment_marker on GPIO {pin_number} held active for {dur}s")
                try:
                    self._set_output_active(p)
                    stop.wait(dur)
                finally:
                    self._set_output_inactive(p)
                    self._pin_test_stop_flags.pop(pin_number, None)
                    self.logger.info(f"test_pin: finished on GPIO {pin_number}")

        elif mode == "experiment_start":
            delay_s = float(pin_config.get("delay_s", 0.001))
            pulse_duration_s = float(pin_config.get("pulse_duration_s", 0.02))

            def _run_test(p, stop, dur):
                self.logger.info(
                    f"test_pin: experiment_start on GPIO {pin_number} "
                    f"delay={delay_s}s pulse={pulse_duration_s}s for {dur}s")
                try:
                    deadline = time.monotonic() + dur
                    if stop.wait(min(delay_s, max(0.0, deadline - time.monotonic()))):
                        return
                    if time.monotonic() >= deadline:
                        return
                    self._set_output_active(p)
                    remaining = max(0.0, deadline - time.monotonic())
                    stop.wait(min(pulse_duration_s, remaining))
                finally:
                    self._set_output_inactive(p)
                    self._pin_test_stop_flags.pop(pin_number, None)
                    self.logger.info(f"test_pin: finished on GPIO {pin_number}")

        else:
            # Generic fallback: 2 Hz square wave
            def _run_test(p, stop, dur):
                self.logger.info(f"test_pin: 2 Hz pulse on GPIO {pin_number} for {dur}s")
                try:
                    deadline = time.monotonic() + dur
                    while time.monotonic() < deadline and not stop.is_set():
                        self._set_output_active(p)
                        stop.wait(0.25)
                        if stop.is_set():
                            break
                        self._set_output_inactive(p)
                        stop.wait(0.25)
                finally:
                    self._set_output_inactive(p)
                    self._pin_test_stop_flags.pop(pin_number, None)
                    self.logger.info(f"test_pin: finished on GPIO {pin_number}")

        t = threading.Thread(
            target=_run_test,
            args=(pin_obj, stop_event, duration),
            daemon=True,
            name=f"test-pin-{pin_number}",
        )
        t.start()
        return {"result": "success", "message": f"Running {mode or '2 Hz'} test on GPIO {pin_number} for {duration}s"}


    def _stop_all_pin_tests(self):
        """Cancel any in-progress pin tests (called on recording start and cleanup)."""
        for stop_event in list(self._pin_test_stop_flags.values()):
            stop_event.set()
        self._pin_test_stop_flags.clear()


    def pulse_pin(self, pin: int, duration_ms: float = 20.0) -> dict:
        """Drive a single one-shot pulse on an output pin and report both
        edge timestamps.

        For an external caller (REST POST /api/v1/modules/<id>/pulse)
        marking a moment during an active recording -- a closed-loop
        stimulus or a detected-behaviour marker -- as opposed to test_pin's
        bench-only, mode-replaying, cancellable test signal.

        Blocks the calling (command-dispatch) thread for duration_ms
        (clamped to [0, _MAX_PULSE_MS]) so the returned onset_ns/offset_ns
        are this module's own measurement, not something the caller has to
        correlate from a later async ack.

        Refuses a pin currently driven by a running generator
        (experiment_clock/pseudorandom/interval_pulse) to avoid two threads
        racing the same GPIO line -- configure the pin with mode "None" (a
        plain output, held inactive, no generator) to use it for
        API-triggered pulses.
        """
        pin_number = int(pin)
        duration_ms = max(0.0, min(float(duration_ms), self._MAX_PULSE_MS))

        if pin_number not in self.pin_configs:
            return {"result": "error", "message": f"Pin {pin_number} is not configured"}

        pin_obj = next(
            (p for p in self.output_pins if p.pin.number == pin_number), None)
        if pin_obj is None:
            return {
                "result": "error",
                "message": f"Pin {pin_number} is not an output pin — cannot pulse it",
            }

        refused = self._scheduled_pin_refusal(pin_number)
        if refused:
            return refused

        gen_thread = self.generator_threads.get(pin_number)
        if gen_thread is not None and gen_thread.is_alive():
            mode = self.pin_configs[pin_number].get("mode")
            return {
                "result": "error",
                "message": (
                    f"Pin {pin_number} is driven by a running {mode} generator — "
                    f"set its mode to \"None\" to free it for API-triggered pulses"
                ),
            }

        onset_ns = time.time_ns()
        self._set_output_active(pin_obj)
        self._write_ttl_event(onset_ns, pin_number, TTLValue.HIGH, source="api")
        time.sleep(duration_ms / 1000.0)
        offset_ns = time.time_ns()
        self._set_output_inactive(pin_obj)
        self._write_ttl_event(offset_ns, pin_number, TTLValue.LOW, source="api")

        self.logger.info(f"pulse_pin: GPIO {pin_number} for {duration_ms}ms")
        return {
            "result": "success",
            "pin": pin_number,
            "duration_ms": duration_ms,
            "onset_ns": onset_ns,
            "offset_ns": offset_ns,
        }


    """Session protocol (plans/session-protocol.md, phase 1)"""

    # A re-armed module skips protocol edges more than this far in the past
    # (logged as missed) instead of firing them late in a burst.
    _PROTOCOL_RESUME_GRACE_S = 0.25
    # The worker sleeps to this long before each deadline, then spins.
    _PROTOCOL_SPIN_S = 0.002
    _PROTOCOL_LATE_LOG_LIMIT = 10

    def _scheduled_pin_refusal(self, pin_number: int) -> dict | None:
        """Manual drives of a protocol-owned pin are refused mid-session
        (decided 2026-11-16): the protocol is the only thing driving it, so
        the data matches the plan. Outside a recording they're bench tests."""
        if pin_number in self.scheduled_pins and self.is_recording:
            return {
                "result": "error",
                "message": (f"Pin {pin_number} is a scheduled pin driven by the "
                            f"session protocol — manual pulses are disabled "
                            f"while recording"),
            }
        if pin_number in self.scheduled_pins and self._protocol_test_running():
            return {
                "result": "error",
                "message": (f"Pin {pin_number} is running a protocol test — "
                            f"stop the test first"),
            }
        return None

    # ── Protocol test (bench run of the routine, no recording) ──────────────
    # The test lead: the first edge at t = 0 lands this long after the
    # command, so it isn't late by however long setup took.
    _PROTOCOL_TEST_LEAD_S = 0.2

    def _protocol_test_running(self) -> bool:
        return bool(self._protocol_status.get("test")
                    and self._protocol_status.get("running"))

    def _send_protocol_test_status(self, state: str, **extra) -> None:
        msg = {"type": "ttl_protocol_test", "state": state}
        msg.update(extra)
        try:
            self.facade.send_status(msg)
        except Exception as e:                              # noqa: BLE001 -- status is best effort
            self.logger.debug(f"Could not send protocol test status: {e}")

    def _refuse_protocol_test(self, message: str) -> dict:
        self._send_protocol_test_status("refused", message=message)
        return {"result": "error", "message": message}

    def test_protocol(self, protocol: dict | None = None,
                      start_at: float | None = None) -> dict:
        """Run *protocol* (default: the current session's) on the
        scheduled pins now, timed exactly as in a recording, without
        recording: nothing is written to a CSV or the session, and every
        scheduled pin is set inactive at the end (or on stop). Refused while
        recording. Progress goes out as `ttl_protocol_test` status messages
        (running / finished / stopped / error). *start_at*: the protocol's
        t = 0 as wall-clock seconds (the controller gives the TTL and sound
        modules the same one for a rig test); default shortly after the
        command, as is one already more than 1 s past."""
        if self.is_recording:
            return self._refuse_protocol_test(
                "Can't test the protocol while recording — it is already running "
                "as part of the session")
        if self._protocol_thread is not None and self._protocol_thread.is_alive():
            return self._refuse_protocol_test(
                "A protocol test is already running — stop it first")
        expansion = self._expand_protocol(protocol)
        if expansion is None:
            return self._refuse_protocol_test("No protocol to test")
        if not expansion.ok:
            message = "Protocol invalid: " + "; ".join(expansion.errors[:5])
            if not self.scheduled_pins:
                message += " (no pins are in Scheduled mode on this module: save the Pins tab first)"
            return self._refuse_protocol_test(message)
        if not expansion.edges and not expansion.leds:
            return self._refuse_protocol_test("The protocol has no steps for this module")
        self._stop_led_test()

        # Clear any bench pin test on those pins so nothing else drives them.
        for pn in expansion.pins:
            flag = self._pin_test_stop_flags.pop(pn, None)
            if flag is not None:
                flag.set()

        now = time.time()
        try:
            t0 = float(start_at) if start_at is not None else None
        except (TypeError, ValueError):
            t0 = None
        if t0 is None or t0 != t0 or t0 in (float("inf"), float("-inf")) or t0 < now - 1.0:
            t0 = now + self._PROTOCOL_TEST_LEAD_S
        self._protocol_status = {
            "running": True,
            "test": True,
            "session_start_at": t0,
            "resumed": False,
            "total_edges": len(expansion.edges),
            "next_index": 0,
            "next_at": t0 + expansion.edges[0].t_s if expansion.edges else None,
            "fired": 0,
            "missed": 0,
            "late": 0,
            "max_late_ms": 0.0,
            "end_state": "all_inactive",
            "finished": False,
            **self._led_status_fields(len(expansion.leds), 0),
        }
        self._protocol_stop = threading.Event()
        self._protocol_thread = threading.Thread(
            target=self._protocol_worker,
            args=(expansion.edges, t0, 0, {}, "all_inactive", self._protocol_stop),
            kwargs={"log_events": False, "on_done": self._protocol_test_done,
                    "leds": (expansion.leds, 0, None) if expansion.leds else None},
            daemon=True,
            name="ttl-protocol-test",
        )
        self._protocol_thread.start()
        info = {
            "started_at": t0,
            "duration_s": round(expansion.duration_s, 6),
            "edges": len(expansion.edges),
            "pins": expansion.pins,
            "led_cues": len(expansion.leds),
            "strips": expansion.strips,
            "warnings": expansion.warnings,
        }
        self._send_protocol_test_status("running", **info)
        self.logger.info(
            f"TTL protocol test: {len(expansion.edges)} edges over "
            f"{expansion.duration_s:.3f}s on pins {expansion.pins}")
        return {"result": "success", **info}

    def stop_protocol_test(self) -> dict:
        """Stop a running protocol test; its pins go inactive."""
        if not self._protocol_test_running():
            self._send_protocol_test_status("stopped", message="No protocol test was running")
            return {"result": "success", "message": "No protocol test was running"}
        self._stop_protocol()
        return {"result": "success"}

    def _protocol_test_done(self, status: dict, error: str | None) -> None:
        if error:
            state = "error"
        elif status.get("finished"):
            state = "finished"
        else:
            state = "stopped"
        self._send_protocol_test_status(
            state, fired=status.get("fired", 0), edges=status.get("total_edges", 0),
            late=status.get("late", 0), max_late_ms=status.get("max_late_ms", 0.0),
            led_fired=status.get("led_fired", 0), led_late=status.get("led_late", 0),
            led_max_late_ms=status.get("led_max_late_ms", 0.0),
            message=error)

    def _session_protocol(self):
        """The protocol the controller sent with this session's
        start_recording, or None."""
        return getattr(getattr(self, "recording", None), "session_protocol", None)

    def _expand_protocol(self, protocol=None):
        """Expand *protocol* (default: the session's) against this module's
        scheduled pins. None when there's no protocol to run.

        Protocols come with the session (picked in the New Session form);
        `ttl.protocol` in the module's settings is no longer run."""
        if protocol is None:
            protocol = self._session_protocol()
            if self.config.get("ttl.protocol", None):
                self.logger.warning(
                    "ttl.protocol in this module's settings is no longer used: "
                    "protocols are picked per session (move it to the library "
                    "from the TTL card's Protocol tab)")
        if not protocol:
            if self.scheduled_pins:
                self.logger.warning(
                    f"Scheduled pin(s) {self.scheduled_pins} but this session has "
                    f"no protocol — they stay inactive")
            return None
        # module_type: a protocol's sound steps are the sound module's to
        # run and check, not this module's.
        return session_protocol.expand(
            protocol,
            module_id=getattr(self, "module_id", None),
            module_type="ttl",
            allowed_pins=set(self.scheduled_pins),
            led_strips=self._led_strip_counts(),
        )

    def validate_protocol(self, protocol: dict | None = None) -> dict:
        """Check a protocol (default: the current session's) without
        running it: errors, warnings, edge count, duration."""
        exp = self._expand_protocol(protocol)
        if exp is None:
            return {"result": "error", "errors": ["no protocol configured"],
                    "warnings": []}
        return {
            "result": "success" if exp.ok else "error",
            "errors": exp.errors,
            "warnings": exp.warnings,
            "edges": len(exp.edges),
            "led_cues": len(exp.leds),
            "duration_s": round(exp.duration_s, 6),
            "pins": exp.pins,
            "strips": exp.strips,
            "end_state": exp.end_state,
        }

    def protocol_status(self) -> dict:
        """The protocol runner's progress: next edge, late and missed counts."""
        return dict(self._protocol_status)

    def _protocol_state_path(self) -> str:
        # recording_folder is <root>/recordings/pending: keep the state beside
        # <root>/recordings, outside anything the export scans.
        root = os.path.dirname(os.path.dirname(self.facade.get_recording_folder()))
        return os.path.join(root, "ttl_protocol_state.json")

    @staticmethod
    def _protocol_hash(protocol) -> str:
        """Identifies a protocol, so a re-arm resumes only the same one."""
        canonical = json.dumps(protocol, sort_keys=True)
        return hashlib.sha256(canonical.encode()).hexdigest()[:16]

    def _resolve_protocol_start(self, protocol_hash: str) -> tuple[float, bool]:
        """t = 0 for the protocol, and whether this is a resume.

        Normally the controller says (protocol_start_at, the session's
        recording start). Without it (an older controller): the first
        start_recording carries the session's PTP start time (start_at),
        re-arms after a dropout don't. So the first
        start writes t0 to a small state file, and a start without start_at
        in the same session with the same protocol picks it up again (even
        after a module restart), keeping every step on the session's clock.
        """
        recording = getattr(self, "recording", None)
        intended = getattr(recording, "recording_intended_start_at", None)
        session = self.facade.get_current_session_name()
        path = self._protocol_state_path()
        # The controller sends the session's t = 0 with every start_recording
        # of a protocol session: that's authoritative. It's a resume unless
        # this is the session's first start (whose start_at is that t = 0).
        sent_t0 = getattr(recording, "session_protocol_start_at", None)
        if isinstance(sent_t0, (int, float)) and sent_t0 > 0:
            resumed = intended is None or abs(float(intended) - float(sent_t0)) > 0.5
            try:
                with open(path, "w") as f:
                    json.dump({"session": session, "t0": sent_t0, "hash": protocol_hash}, f)
            except OSError:
                pass
            return float(sent_t0), resumed
        if intended is None and session:
            try:
                with open(path) as f:
                    state = json.load(f)
                if (state.get("session") == session
                        and state.get("hash") == protocol_hash):
                    return float(state["t0"]), True
            except (OSError, ValueError, KeyError, TypeError):
                pass
        t0 = intended or getattr(recording, "recording_start_time", None) or time.time()
        try:
            with open(path, "w") as f:
                json.dump({"session": session, "t0": t0, "hash": protocol_hash}, f)
        except OSError as e:
            self.logger.warning(f"Could not save protocol start state ({e}); "
                                f"a re-arm would restart the protocol")
        return float(t0), False

    def _start_protocol(self, expansion, csv_filename: str) -> None:
        protocol = self._session_protocol()
        t0, resumed = self._resolve_protocol_start(self._protocol_hash(protocol))
        now = time.time()
        edges = expansion.edges

        start_index = 0
        restore: dict[int, str] = {}
        led_cues = expansion.leds
        led_start = 0
        led_restore = None
        if resumed:
            cutoff = (now - t0) - self._PROTOCOL_RESUME_GRACE_S
            while start_index < len(edges) and edges[start_index].t_s < cutoff:
                start_index += 1
            restore = session_protocol.state_at(edges[:start_index], cutoff)
            while led_start < len(led_cues) and led_cues[led_start].t_s < cutoff:
                led_start += 1
            if led_start:
                led_restore = session_protocol.led_frames(
                    led_cues[:led_start], self._led_strip_counts())

        for w in expansion.warnings:
            self.logger.warning(f"TTL protocol: {w}")

        self._protocol_status = {
            "running": True,
            "session_start_at": t0,
            "resumed": resumed,
            "total_edges": len(edges),
            "next_index": start_index,
            "next_at": (t0 + edges[start_index].t_s) if start_index < len(edges) else None,
            "fired": 0,
            "missed": start_index if resumed else 0,
            "late": 0,
            "max_late_ms": 0.0,
            "end_state": expansion.end_state,
            "finished": False,
            **self._led_status_fields(len(led_cues), led_start if resumed else 0),
        }
        self._protocol_error = None

        # Start the worker before the file I/O below: on the rig, writing and
        # staging the record first made the t = 0 edge 5.7 ms late.
        self._protocol_stop = threading.Event()
        self._protocol_thread = threading.Thread(
            target=self._protocol_worker,
            args=(edges, t0, start_index, restore, expansion.end_state,
                  self._protocol_stop),
            kwargs={"leds": (led_cues, led_start, led_restore) if led_cues else None},
            daemon=True,
            name="ttl-protocol",
        )
        self._protocol_thread.start()

        record = {
            "format": "saviour.ttl_protocol/1",
            "module_id": getattr(self, "module_id", None),
            "session": self.facade.get_current_session_name(),
            "session_start_at": t0,
            "runner_started_at": now,
            "resumed": resumed,
            "missed_edges": start_index if resumed else 0,
            "late_threshold_ms": session_protocol.LATE_THRESHOLD_S * 1000,
            "end_state": expansion.end_state,
            "warnings": expansion.warnings,
            "protocol": protocol,
            "edges": [e.to_dict() for e in edges],
            "led_cues": [c.to_dict() for c in led_cues],
            "led_strips": {n: {"count": st.count, "driver": st.driver_kind,
                               "bus": st.bus, "device": st.device, "order": st.order,
                               "rgbw": st.rgbw, "label": st.label,
                               "data_gpio": st.data_gpio}
                           for n, st in getattr(self, "led_strips", {}).items()},
        }
        stem = csv_filename[:-4] if csv_filename.endswith(".csv") else csv_filename
        record_path = f"{stem}_protocol.json"
        try:
            with open(record_path, "w") as f:
                json.dump(record, f, indent=1)
            self.facade.add_session_file(record_path)
            self.facade.stage_file_for_export(record_path)
        except OSError as e:
            self.logger.error(f"Could not write {record_path}: {e}")

        if resumed:
            self.logger.warning(
                f"TTL protocol resumed at t={now - t0:.3f}s: skipped "
                f"{start_index} past edge(s), restoring {restore}")
        else:
            self.logger.info(
                f"TTL protocol starting: {len(edges)} edges over "
                f"{expansion.duration_s:.3f}s on pins {expansion.pins}"
                + (f", {len(led_cues)} LED cues on strips {expansion.strips}"
                   if led_cues else ""))


    def _stop_protocol(self) -> None:
        thread = self._protocol_thread
        self._protocol_stop.set()
        if thread is not None and thread.is_alive() \
                and thread is not threading.current_thread():
            thread.join(timeout=2.0)
        self._protocol_thread = None

    def _protocol_worker(self, edges, t0: float, start_index: int,
                         restore: dict, end_state: str,
                         stop: threading.Event, *, log_events: bool = True,
                         on_done=None, leds=None) -> None:
        """Fire *edges* at t0 + t on their pins. *log_events* False (a bench
        test) leaves the TTL CSV alone; *on_done(status, error)* runs last.
        *leds*: (LED cues, first index, frames to restore or None), run on
        their own thread (a strip write takes ~30 us an LED, which would make
        pin edges late); the run finishes when both have."""
        try:
            os.sched_setscheduler(0, os.SCHED_FIFO, os.sched_param(70))
        except (PermissionError, AttributeError, OSError) as e:
            self.logger.debug(f"Protocol runner: SCHED_FIFO unavailable ({e})")

        pins = {p.pin.number: p for p in self.output_pins}
        level = {pn: "low" for pn in self.scheduled_pins}
        status = self._protocol_status
        threshold = session_protocol.LATE_THRESHOLD_S
        error = None

        def drive(pin_number: int, new_level: str, source: str,
                  target: float | None = None) -> float:
            """Set the pin, stamp it, log it; returns lateness in seconds
            against *target* (0 when there's no deadline)."""
            pin_obj = pins[pin_number]
            if new_level == "high":
                self._set_output_active(pin_obj)
            else:
                self._set_output_inactive(pin_obj)
            ts = time.time_ns()
            level[pin_number] = new_level
            late_s = (ts / 1e9 - target) if target is not None else 0.0
            if not log_events:
                return late_s
            if target is not None:
                source = f"{source} late_ms={late_s * 1000:.3f}"
            self._write_ttl_event(
                ts, pin_number,
                TTLValue.HIGH if new_level == "high" else TTLValue.LOW,
                source=source)
            return late_s

        def all_low(source: str) -> None:
            for pn, lv in list(level.items()):
                if lv == "high" and pn in pins:
                    drive(pn, "low", source)

        led_abort = threading.Event()
        led_thread = None
        if leds:
            led_thread = threading.Thread(
                target=self._led_worker,
                args=(leds[0], t0, leds[1], leds[2], end_state, stop, led_abort),
                kwargs={"log_events": log_events},
                daemon=True, name="ttl-leds")
            led_thread.start()

        try:
            for pn, lv in restore.items():
                if lv == "high":
                    drive(pn, "high", "protocol resume")

            for index in range(start_index, len(edges)):
                edge = edges[index]
                target = t0 + edge.t_s
                status["next_index"] = index
                status["next_at"] = target
                while True:
                    remaining = target - time.time()
                    if remaining <= 0:
                        break
                    if remaining > self._PROTOCOL_SPIN_S:
                        if stop.wait(remaining - self._PROTOCOL_SPIN_S):
                            break
                    elif stop.is_set():
                        break
                if stop.is_set():
                    all_low("protocol stopped")
                    return
                late_s = drive(edge.pin, edge.level,
                               f"protocol step={edge.step} {edge.action}", target)
                status["fired"] += 1
                late_ms = late_s * 1000
                if late_ms > status["max_late_ms"]:
                    status["max_late_ms"] = round(late_ms, 3)
                if late_s > threshold:
                    status["late"] += 1
                    if status["late"] <= self._PROTOCOL_LATE_LOG_LIMIT:
                        self.logger.warning(
                            f"TTL protocol step {edge.step} ({edge.action}) on pin "
                            f"{edge.pin} fired {late_ms:.1f} ms late")

            status["next_index"] = len(edges)
            status["next_at"] = None
            if end_state == "all_inactive":
                all_low("protocol end")
            if led_thread is not None:
                led_thread.join()
                if stop.is_set():
                    return
            status["finished"] = True
            self.logger.info(
                f"TTL protocol finished: {status['fired']} edges, "
                f"{status['late']} late, max {status['max_late_ms']} ms"
                + (f"; {status.get('led_fired', 0)} LED cues, "
                   f"{status.get('led_late', 0)} late, max "
                   f"{status.get('led_max_late_ms', 0.0)} ms" if leds else ""))
        except Exception as e:
            error = str(e)
            # A bench test's failure isn't a recording failure.
            if log_events:
                self._protocol_error = error
            self.logger.exception(f"TTL protocol runner failed: {e}")
            try:
                all_low("protocol error")
            except Exception:
                self.logger.exception("Could not set scheduled pins inactive")
        finally:
            if led_thread is not None and led_thread.is_alive():
                led_abort.set()
                led_thread.join(timeout=2.0)
            status["running"] = False
            if on_done is not None:
                try:
                    on_done(status, error)
                except Exception:
                    self.logger.exception("Protocol on_done callback failed")


    """LED strips (plans/ttl-led-strip.md)"""

    # The LED runner: below the edge runner (70), so a pin edge due while a
    # strip is being written still goes first.
    _LED_PRIORITY = 60
    _LED_TEST_MAX_S = 30.0
    # Instance state set in __init__; class defaults for objects built
    # without it (the tests' __new__).
    _led_file_handle = None
    current_led_filename = None
    _led_test_thread = None

    def _led_strip_counts(self) -> dict[str, int]:
        """The open strips, name -> LED count (what a protocol may drive)."""
        return {n: st.count for n, st in getattr(self, "led_strips", {}).items()}

    @staticmethod
    def _led_status_fields(total: int, missed: int) -> dict:
        return {"led_total": total, "led_next_index": missed, "led_fired": 0,
                "led_missed": missed, "led_late": 0, "led_max_late_ms": 0.0}

    def _close_led_strips(self) -> None:
        for name, st in list(getattr(self, "led_strips", {}).items()):
            try:
                st.fill((0, 0, 0))
                st.show()
            except Exception as e:  # noqa: BLE001 -- best effort on the way out
                self.logger.debug(f"LED strip {name}: could not turn off ({e})")
            try:
                st.close()
            except Exception as e:  # noqa: BLE001
                self.logger.debug(f"LED strip {name}: close failed ({e})")
        self.led_strips = {}

    # The boot config the strips need (led_strip.sync_boot_config), written
    # by the module itself when its strips change, and a flag on /run (gone
    # after a reboot) while a written change hasn't taken effect yet.
    BOOT_CONFIG_TXT = "/boot/firmware/config.txt"
    LED_REBOOT_FLAG = "/run/saviour/led-strips-reboot-required"

    def _sync_led_boot_config(self, strips: dict) -> None:
        """Bring config.txt's LED strip lines in line with *strips*. Only as
        root on a Pi (saviour.service runs as root); never fatal."""
        if not os.path.exists(self.BOOT_CONFIG_TXT) or os.geteuid() != 0:
            return
        try:
            lines = led_strip.sync_boot_config(strips, self.BOOT_CONFIG_TXT)
        except Exception as e:  # noqa: BLE001 -- a strip problem mustn't stop the module
            self.logger.error(f"LED strips: could not update {self.BOOT_CONFIG_TXT}: {e}")
            return
        if lines is None:
            return
        self.logger.info(f"LED strips: wrote {self.BOOT_CONFIG_TXT} "
                         f"({'; '.join(lines) or 'no lines'}); reboot to apply")
        try:
            os.makedirs(os.path.dirname(self.LED_REBOOT_FLAG), exist_ok=True)
            with open(self.LED_REBOOT_FLAG, "w") as f:
                f.write("\n".join(lines) + "\n")
        except OSError as e:
            self.logger.warning(f"LED strips: could not write {self.LED_REBOOT_FLAG}: {e}")

    def _led_reboot_required(self) -> bool:
        return os.path.exists(self.LED_REBOOT_FLAG)

    def _open_led_strips(self) -> None:
        """(Re)open every strip in ``ttl.led_strips``, all LEDs off. A strip
        that can't open (bad settings, its pins used as TTL pins or by
        another strip, no device node) is left out with the reason in
        _led_strip_errors."""
        self._close_led_strips()
        errors: dict[str, str] = {}
        cfg = self.config.get("ttl.led_strips", {}) or {}
        if not isinstance(cfg, dict):
            cfg = {}
        self._sync_led_boot_config(cfg)
        pins = set()
        for p in (self.pin_configs or {}):
            try:
                pins.add(int(p))
            except (TypeError, ValueError):
                pass
        device_owner: dict[str, str] = {}
        gpio_owner: dict[int, str] = {}
        kernel_pio = None
        for name, sc in cfg.items():
            problems = led_strip.validate_config(name, sc)
            if problems:
                errors[name] = "; ".join(problems)
                continue
            if sc.get("driver") == "pio" and not sc.get("mock"):
                # The node the kernel made for this GPIO, whatever the
                # config's device says (nodes are numbered in probe order).
                if kernel_pio is None:
                    kernel_pio = self._kernel_pio_devices()
                actual = kernel_pio.get(sc.get("gpio"))
                if actual and actual["device"] != sc.get("device"):
                    self.logger.info(
                        f"LED strip {name!r}: GPIO {sc.get('gpio')} is "
                        f"{actual['device']} (config said {sc.get('device')})")
                    sc = {**sc, "device": actual["device"]}
                if actual and actual["count"] != sc.get("count"):
                    self.logger.warning(
                        f"LED strip {name!r}: the kernel has {actual['count']} "
                        f"LEDs on GPIO {sc.get('gpio')}, config says "
                        f"{sc.get('count')}: reboot to apply the new count")
            res = led_strip.resources(sc)
            what = (f"bus {sc['bus']}" if res["driver"] == "spi"
                    else f"GPIO {res['data_gpio']}")
            if res["device"] in device_owner:
                errors[name] = (f"LED strip {name!r}: {res['device']} is already "
                                f"used by strip {device_owner[res['device']]!r}")
                continue
            shared = sorted(g for g in res["claims"] if g in gpio_owner)
            if shared:
                errors[name] = (
                    f"LED strip {name!r}: {what} needs GPIO "
                    f"{', '.join(map(str, shared))}, already used by strip "
                    f"{gpio_owner[shared[0]]!r}")
                continue
            clash = sorted(pins & set(res["claims"]))
            if clash:
                errors[name] = (
                    f"LED strip {name!r}: {what} needs GPIO "
                    f"{', '.join(map(str, res['claims']))}, but GPIO "
                    f"{', '.join(map(str, clash))} {'is a TTL pin' if len(clash) == 1 else 'are TTL pins'}"
                    f": move the pin or pick "
                    f"{'another bus' if res['driver'] == 'spi' else 'another GPIO'}")
                continue
            device_owner[res["device"]] = name
            gpio_owner.update({g: name for g in res["claims"]})
            if not sc.get("mock") and not os.path.exists(res["device"]) \
                    and self._led_reboot_required():
                errors[name] = (f"LED strip {name!r}: the boot config for it is "
                                f"written; reboot the module to start it")
                continue
            if not sc.get("mock") and not os.path.exists(res["device"]):
                hint = (" (the kernel numbers the nodes in probe order; the "
                        "module finds each strip's node by GPIO; num_leds must "
                        "match the LED count)" if res["driver"] == "pio" else "")
                errors[name] = (
                    f"LED strip {name!r}: no {res['device']}: add "
                    f"{' and '.join(repr(x) for x in res['boot_config'])} to "
                    f"/boot/firmware/config.txt and reboot (`sudo saviour-config "
                    f"--apply-led-strips` writes them){hint}")
                continue
            try:
                st = led_strip.LedStrip(name, sc)
                st.show()
            except Exception as e:  # noqa: BLE001 -- one bad strip mustn't stop the module
                errors[name] = f"LED strip {name!r}: {e}"
                continue
            self.led_strips[name] = st
            self.logger.info(
                f"LED strip {name!r}: {st.count} "
                f"{'RGBW' if st.rgbw else 'RGB'} LEDs on {self._led_where(st)} "
                f"(data GPIO {st.data_gpio}){' [mock]' if st.mock else ''}")
        for msg in errors.values():
            self.logger.error(msg)
        self._led_strip_errors = errors
        self._publish_led_strip_status()

    @staticmethod
    def _led_where(st) -> str:
        """"spi0" or "PIO /dev/leds0": how logs name a strip's driver."""
        return st.bus if st.driver_kind == "spi" else f"PIO {st.device}"

    def _led_strip_info(self) -> dict:
        return {
            "strips": {
                n: {"count": st.count, "driver": st.driver_kind, "bus": st.bus,
                    "device": st.device, "data_gpio": st.data_gpio,
                    "claims": st.claims, "order": st.order, "rgbw": st.rgbw,
                    "label": st.label, "mock": st.mock,
                    "lit": st.lit(), "last_shown_ns": st.last_shown_ns}
                for n, st in self.led_strips.items()},
            "errors": dict(self._led_strip_errors),
            "reboot_required": self._led_reboot_required(),
        }

    def _publish_led_strip_status(self) -> None:
        """Report the strips in the ``led_strip_status`` runtime section (the
        TTL card and protocol designer read it), not saved to disk."""
        info = self._led_strip_info()
        for st in info["strips"].values():
            st.pop("lit", None)
            st.pop("last_shown_ns", None)
        info["buses"] = led_strip.BUSES
        info["pio"] = led_strip.PIO
        try:
            self.config.set("led_strip_status", info, persist=False)
        except Exception as e:  # noqa: BLE001 -- reporting must not stop the module
            self.logger.debug(f"Could not store led_strip_status: {e}")

    @check()
    def _check_led_strips(self) -> tuple[bool, str]:
        """Every configured LED strip is open."""
        errors = getattr(self, "_led_strip_errors", {})
        if errors:
            return False, "; ".join(errors.values())
        strips = getattr(self, "led_strips", {})
        if not strips:
            return True, "No LED strips"
        return True, "LED strips: " + ", ".join(
            f"{n} ({st.count}{' RGBW' if st.rgbw else ''} on "
            f"{self._led_where(st)}{', mock' if st.mock else ''})"
            for n, st in strips.items())

    def _open_led_file(self, ttl_filename: str) -> None:
        """The LED events CSV beside the TTL one (same segment); caller holds
        _ttl_file_lock."""
        stem = ttl_filename[:-4] if ttl_filename.endswith(".csv") else ttl_filename
        name = f"{stem}_leds.csv"
        try:
            self._led_file_handle = open(name, "w", buffering=1)
            self._led_file_handle.write(
                "Timestamp_nanoseconds,strip,first,last,r,g,b,step,source,late_ms,w\n")
            self.current_led_filename = name
            self.facade.add_session_file(name)
        except Exception as e:  # noqa: BLE001
            self.logger.error(f"Failed to open LED events file {name}: {e}")
            self._led_file_handle = None

    def _write_led_event(self, ts_ns: int, strip: str, first: int, last, rgb,
                         step: str = "", source: str = "",
                         late_ms: float | None = None) -> None:
        """One row of the LED CSV. *rgb*: (r, g, b) or (r, g, b, w), the
        values the strip was sent (w last, after late_ms, so older parsers
        that index columns still read the same fields)."""
        w = rgb[3] if len(rgb) > 3 else 0
        with self._ttl_file_lock:
            handle = getattr(self, "_led_file_handle", None)
            if handle:
                handle.write(
                    f"{ts_ns},{strip},{first},{'' if last is None else last},"
                    f"{rgb[0]},{rgb[1]},{rgb[2]},{step},{source},"
                    f"{'' if late_ms is None else f'{late_ms:.3f}'},{w}\n")

    @staticmethod
    def _cue_color(st, cue) -> tuple[int, int, int, int]:
        """What *cue* sends to strip *st*: (r, g, b, w), w = 0 on RGB."""
        r, g, b, w = cue.rgbw()
        return (r, g, b, w if st.rgbw else 0)

    def _kernel_pio_devices(self) -> dict:
        return led_strip.kernel_pio_devices()

    def _leds_all_off(self, source: str, log: bool = True, force: bool = False) -> None:
        """Every lit strip off, logged (when *log*) in the LED CSV. *force*:
        blank every strip, lit or not, twice (the kernel driver can drop a
        frame without telling us, so the software's idea of "off" may be
        wrong; the Off button and the end of a test use this)."""
        for name, st in list(getattr(self, "led_strips", {}).items()):
            try:
                was_lit = st.lit()
                if not was_lit and not force:
                    continue
                st.fill((0, 0, 0))
                ts = st.show()
                if force:
                    ts = st.show()
                if log and was_lit:
                    self._write_led_event(ts, name, 1, st.count, (0, 0, 0),
                                          source=source)
            except Exception as e:  # noqa: BLE001
                self.logger.error(f"LED strip {name}: could not turn off: {e}")

    def _led_worker(self, cues, t0: float, start_index: int, restore,
                    end_state: str, stop: threading.Event,
                    abort: threading.Event, *, log_events: bool = True) -> None:
        """Show *cues* at t0 + t. Cues at the same instant are applied
        together, then each strip they touch is written once and the time the
        write returned is logged against every cue on it."""
        try:
            os.sched_setscheduler(0, os.SCHED_FIFO,
                                  os.sched_param(self._LED_PRIORITY))
        except (PermissionError, AttributeError, OSError) as e:
            self.logger.debug(f"LED runner: SCHED_FIFO unavailable ({e})")
        status = self._protocol_status
        strips = dict(self.led_strips)
        threshold = session_protocol.LATE_THRESHOLD_S

        def halted() -> bool:
            return stop.is_set() or abort.is_set()

        try:
            for name, pixels in (restore or {}).items():
                st = strips.get(name)
                if st is not None:
                    st.load(pixels)
                    ts = st.show()
                    if log_events:
                        self._write_led_event(ts, name, 1, st.count,
                                              (-1, -1, -1, -1),
                                              source="protocol resume")
            i = start_index
            while i < len(cues):
                target = t0 + cues[i].t_s
                status["led_next_index"] = i
                while True:
                    remaining = target - time.time()
                    if remaining <= 0 or halted():
                        break
                    if remaining > self._PROTOCOL_SPIN_S:
                        # Short waits: the abort flag isn't the stop event.
                        if stop.wait(min(remaining - self._PROTOCOL_SPIN_S, 0.1)):
                            break
                if halted():
                    break
                j = i + 1
                while j < len(cues) and cues[j].t_s <= cues[i].t_s + 1e-9:
                    j += 1
                batch = cues[i:j]
                touched: list[str] = []
                for c in batch:
                    st = strips.get(c.strip)
                    if st is None:
                        continue
                    st.set(c.first, c.last, c.rgbw())
                    if c.strip not in touched:
                        touched.append(c.strip)
                for name in touched:
                    ts = strips[name].show()
                    late_s = ts / 1e9 - target
                    late_ms = late_s * 1000
                    for c in batch:
                        if c.strip != name:
                            continue
                        status["led_fired"] += 1
                        if log_events:
                            self._write_led_event(
                                ts, name, c.first, c.last,
                                self._cue_color(strips[name], c), step=c.step,
                                source="protocol off" if c.off else "protocol",
                                late_ms=late_ms)
                    if late_ms > status["led_max_late_ms"]:
                        status["led_max_late_ms"] = round(late_ms, 3)
                    if late_s > threshold:
                        status["led_late"] += 1
                        if status["led_late"] <= self._PROTOCOL_LATE_LOG_LIMIT:
                            self.logger.warning(
                                f"LED strip {name}: step {batch[0].step} shown "
                                f"{late_ms:.1f} ms late")
                i = j
            status["led_next_index"] = i
            if halted():
                self._leds_all_off("protocol stopped", log=log_events)
            elif end_state == "all_inactive":
                self._leds_all_off("protocol end", log=log_events)
        except Exception as e:  # noqa: BLE001 -- the run's error, reported below
            if log_events:
                self._protocol_error = f"LED strip: {e}"
            self.logger.exception(f"LED runner failed: {e}")
            try:
                self._leds_all_off("protocol error", log=log_events)
            except Exception:  # noqa: BLE001
                self.logger.exception("Could not turn the LED strips off")

    def _stop_led_test(self) -> None:
        flag = getattr(self, "_led_test_stop", None)
        if flag is not None:
            flag.set()
        thread = getattr(self, "_led_test_thread", None)
        if thread is not None and thread.is_alive() \
                and thread is not threading.current_thread():
            thread.join(timeout=2.0)
        self._led_test_thread = None

    def test_led_strip(self, strip: str | None = None, color: str = "#ffffff",
                       brightness: float = 1.0, seconds: float = 2.0,
                       first: int = 1, last: int | None = None,
                       white: float = 0.0, only: str | None = None) -> dict:
        """Light *strip* (default: every strip) for *seconds*, then off: a
        bench check of the wiring. *only*: "first" or "last" lights just that
        LED of each strip (data line / LED count check). Refused while recording or while a
        protocol (or its test) runs."""
        if self.is_recording:
            return {"result": "error",
                    "message": "Can't test an LED strip while recording"}
        thread = getattr(self, "_protocol_thread", None)
        if thread is not None and thread.is_alive():
            return {"result": "error",
                    "message": "A protocol test is running: stop it first"}
        if not self.led_strips:
            reasons = "; ".join(self._led_strip_errors.values())
            return {"result": "error",
                    "message": "No LED strip is open" + (f" ({reasons})" if reasons else "")}
        names = list(self.led_strips) if not strip else (
            [str(n) for n in strip] if isinstance(strip, (list, tuple)) else [strip])
        missing = [n for n in names if n not in self.led_strips]
        if missing:
            why = self._led_strip_errors.get(missing[0])
            return {"result": "error",
                    "message": why or f"No LED strip {missing[0]!r} on this module"}
        base = {"color": color, "brightness": brightness, "white": white}
        if only in ("first", "last"):
            counts = self._led_strip_counts()
            steps = [{"at_s": 0, "action": "leds", "params": {
                **base, "strip": n,
                "first": 1 if only == "first" else counts.get(n, 1),
                "last": 1 if only == "first" else counts.get(n, 1)}} for n in names]
        elif only:
            return {"result": "error", "message": f"only must be 'first' or 'last' (got {only!r})"}
        else:
            steps = [{"at_s": 0, "action": "leds",
                      "params": {**base, "strips": names, "first": first, "last": last}}]
        exp = session_protocol.expand(
            {"version": 1, "steps": steps},
            module_type="ttl", led_strips=self._led_strip_counts())
        errors: list[str] = list(exp.errors)
        try:
            seconds = float(seconds)
        except (TypeError, ValueError):
            errors.append(f"seconds must be a number (got {seconds!r})")
        if errors:
            return {"result": "error", "message": "; ".join(errors)}
        seconds = min(max(seconds, 0.05), self._LED_TEST_MAX_S)
        self._stop_led_test()
        stop = threading.Event()
        self._led_test_stop = stop
        shown: dict[str, int] = {}
        for c in exp.leds:
            st = self.led_strips[c.strip]
            st.set(c.first, c.last, c.rgbw())
            shown[c.strip] = st.show()

        def off_later() -> None:
            stop.wait(seconds)
            self._leds_all_off("test", log=False, force=True)

        self._led_test_thread = threading.Thread(
            target=off_later, daemon=True, name="ttl-led-test")
        self._led_test_thread.start()
        return {"result": "success", "strips": names, "seconds": seconds,
                "rgb": list(exp.leds[0].rgb()), "rgbw": list(exp.leds[0].rgbw()),
                "shown_ns": shown}

    def stop_led_test(self) -> dict:
        """End a test_led_strip early: every strip off. Leaves a running
        protocol (or recording) alone."""
        if self.is_recording:
            return {"result": "error", "message": "Recording: the strips are the protocol's"}
        thread = getattr(self, "_protocol_thread", None)
        if thread is not None and thread.is_alive():
            return {"result": "error", "message": "A protocol test is running: stop it first"}
        self._stop_led_test()
        self._leds_all_off("test", log=False, force=True)
        return {"result": "success", "stopped": True}

    def led_strip_status(self) -> dict:
        """The strips: count, bus, data GPIO, how many LEDs are lit; and why
        any configured strip isn't open."""
        return {"result": "success", **self._led_strip_info(),
                "buses": led_strip.BUSES, "pio": led_strip.PIO}


    def _start_recording_all_input_pins(self):
        self.logger.info("Starting to record all input pins")
        for pin in self.input_pins:
            self._start_recording_on_output_pin(pin)


    def _start_recording_on_output_pin(self, pin):
        pin.when_pressed = self._handle_input_pin_low
        pin.when_released = self._handle_input_pin_high
        self.logger.info(f"Started monitoring output pin {pin.pin}")


    def _stop_recording(self) -> bool:
        """Stop TTL event recording"""
        try:
            self.logger.info("Attempting to stop TTL specific recording")

            # Stop monitoring all input pins
            self.stop_recording_all_input_pins()

            # Stop all pin generators
            self._stop_pin_generators()

            # Experiment markers go inactive now, with the edge logged
            # before the events file closes.
            self._end_experiment_markers()

            # Return all output pins to resting (inactive) state
            self._set_all_output_pins_inactive()
            self._leds_all_off("recording stopped")

            # Update recording state
            self.recording_stop_time = time.time()
            self.is_recording = False

            led_file = self._led_file_handle and self.current_led_filename
            self._close_ttl_event_file(filename=self.current_ttl_events_filename)
            self.facade.stage_file_for_export(self.current_ttl_events_filename)
            if led_file:
                self.facade.stage_file_for_export(led_file)

            if self.recording.recording_start_time is None:
                self.logger.warning("recording_start_time was None at stop — module may not have started recording")

            # Send status response after successful recording stop
            if hasattr(self, 'communication') and self.communication and self.communication.controller_ip:
                self.communication.send_status({
                    "type": "recording_stopped",
                    "session_id": self.recording_session_id,
                    "status": "success",
                    "recording": False,
                    "message": "Recording completed successfully"
                })
            return True

        except Exception as e:
            self.logger.error(f"Error stopping recording: {e}")
            if hasattr(self, 'communication') and self.communication and self.communication.controller_ip:
                self.communication.send_status({
                    "type": "recording_stopped",
                    "status": "error",
                    "error": str(e)
                })
            return False




    def stop_recording_all_input_pins(self):
        self.logger.info("Stopping to record all input pins")
        for pin in self.input_pins:
            self.stop_recording_on_input_pin(pin)


    def stop_recording_on_input_pin(self, pin):
        pin.when_pressed = None
        pin.when_released = None
        self.logger.info(f"Stopped monitoring input pin {pin.pin}")


    def stop_recording_on_output_pin(self, pin):
        pin.when_pressed = None
        pin.when_released = None
        self.logger.info(f"Stopped monitoring output pin {pin.pin}")


    def _handle_input_pin_low(self, pin):
        """Handle input pin going low (pressed)"""
        ts = time.time_ns()
        self._write_ttl_event(ts, pin.pin.number, TTLValue.LOW)
        self._send_edge_status(pin.pin.number, TTLValue.LOW, ts)
        # DEBUG, not INFO: fires on every edge. An experiment-clock or pulse
        # train at even 10-50 Hz would flood the journal (and trip journald's
        # per-service rate limit, dropping unrelated lines). The authoritative
        # record is the TTL events CSV written above.
        self.logger.debug(f"Input pin {pin.pin} went low (pressed)")


    def _handle_input_pin_high(self, pin):
        """Handle input pin going high (released)"""
        ts = time.time_ns()
        self._write_ttl_event(ts, pin.pin.number, TTLValue.HIGH)
        self._send_edge_status(pin.pin.number, TTLValue.HIGH, ts)
        self.logger.debug(f"Input pin {pin.pin} went high (released)")


    def _send_edge_status(self, pin_number: int, state: TTLValue, timestamp_ns: int):
        """Push a live status message for an input-pin edge, so the
        controller can surface it (Socket.IO, and the /api/v1/events SSE
        stream for an external experiment controller) without waiting for
        export -- the CSV write above is otherwise the only record, and
        that's only readable after the session ends.

        Only called for genuine input edges (_handle_input_pin_low/high),
        never for generator-driven output pulses -- those already have the
        controller-side session_started/stopped bracket and would be a much
        higher-rate, much less interesting source to broadcast live.

        Fires on every edge, unrated-limited (same precedent as RFID's
        _record_ping) -- a very high-rate input source could flood the ZMQ
        status channel; revisit if that's ever a real signal, not a lever
        press or an external trigger.
        """
        comms = getattr(self, "communication", None)
        if comms and comms.controller_ip:
            pin_cfg = self.pin_configs.get(pin_number, {})
            self.communication.send_status({
                "type": "ttl_edge",
                "pin": pin_number,
                "state": state.name,  # "HIGH"/"LOW" -- Enum isn't JSON-serialisable
                "mode": pin_cfg.get("mode"),
                "description": pin_cfg.get("description") or "",
                "timestamp_ns": timestamp_ns,
            })


    def _open_ttl_file(self, filename: str):
        """Open a TTL events CSV file for writing and write the column header."""
        self.logger.info(f"Opening TTL events file: {filename}")
        with self._ttl_file_lock:
            try:
                # line-buffered
                self._ttl_file_handle = open(filename, "w", buffering=1)
                self._ttl_file_handle.write(
                    "Timestamp_nanoseconds,pin_number,pin_mode,pin_state,pin_description,"
                    "pin_role\n")
            except Exception as e:
                self.logger.error(f"Failed to open TTL events file {filename}: {e}")
                self._ttl_file_handle = None
            if getattr(self, "led_strips", None):
                self._open_led_file(filename)


    def _write_ttl_event(
        self, timestamp_ns: int, pin_number: int, state: TTLValue, source: str = ""
    ):
        """Write a TTL event to file.

        `source`, when given (e.g. "api"), is appended to the free-text
        pin_description field so a pulse fired via pulse_pin() is
        distinguishable from one fired by an input edge or a running
        generator -- without changing the CSV's column schema.

        Holds _ttl_file_lock for the check-and-write so this can't race
        _start_next_recording_segment's close/reopen (see the lock's
        docstring in __init__) -- an event that arrives mid-rotation just
        blocks briefly and lands in whichever file is open once the lock is
        released, instead of silently vanishing or hitting a closed handle.
        """
        with self._ttl_file_lock:
            if self._ttl_file_handle:
                pin_config = self.pin_configs[pin_number]
                mode = pin_config.get("mode")
                description = pin_config.get("description") or ""
                if source:
                    description = f"{description} [{source}]".strip()
                # pin_role (plans/ttl-applications-ephys-sync.md) lets
                # post-processing find the sync line instead of guessing.
                role = ttl_application.pin_role(pin_config)
                self._ttl_file_handle.write(
                    f"{timestamp_ns},{pin_number},{mode},{state},{description},"
                    f"{role}\n")


    def _close_ttl_event_file(self, filename=None):
        """Flush and close the current TTL events file."""
        with self._ttl_file_lock:
            try:
                if self._ttl_file_handle:
                    self._ttl_file_handle.flush()
                    self._ttl_file_handle.close()
                    self._ttl_file_handle = None
                    closed_name = filename or self.current_ttl_events_filename
                    self.logger.info(f"Closed TTL events file: {closed_name}")
            except Exception as e:
                self.logger.warning(f"Error closing TTL events file: {e}")
                self._ttl_file_handle = None
            handle = getattr(self, "_led_file_handle", None)
            if handle is not None:
                self._led_file_handle = None
                try:
                    handle.close()
                except OSError as e:
                    self.logger.warning(f"Error closing LED events file: {e}")


    def assign_pins(self):
        """Assign pins based on configuration from config file"""
        try:
            # Clean up any existing GPIO resources first
            self._cleanup_gpio()

            # Get pin configuration from config
            pins_config = self.config.get("ttl.pins", {})

            if not pins_config:
                self.logger.warning("No pin configuration found in config file")
                return

            self.logger.info(f"Assigning pins from config: {pins_config}")

            # Clear existing pin lists
            self.input_pins = []
            self.output_pins = []

            # Clear pin type tracking
            self.pin_configs = {}
            self.experiment_clock_pins = []
            self.pseudorandom_pins = []
            self.interval_pulse_pins = []
            self.experiment_start_pins = []
            self.experiment_marker_pins = []
            self.scheduled_pins = []

            # Track pin assignments for logging
            input_pins_assigned = []
            output_pins_assigned = []

            active_logic = self.config.get("ttl.active_logic", "active_low")
            pull_up = (active_logic == "active_low")
            self.logger.info(f"Assigning pins with active_logic='{active_logic}' (pull_up={pull_up})")

            for pin_number, pin_config in pins_config.items():
                try:
                    pin_number = int(pin_number)
                    pin_type = pin_config.get("mode")

                    # Store pin configuration
                    self.pin_configs[pin_number] = pin_config

                    if pin_type == "input":
                        # Create input pin (Button object) with proper error handling.
                        # bounce_time is gpiozero's "ignore edges within N of the
                        # last edge" debounce, sourced from the per-pin debounce_ms
                        # config key (schema default 50; 0 = no debounce, matching
                        # the prior hardcoded behaviour when the key is absent).
                        debounce_ms = pin_config.get("debounce_ms", 0)
                        bounce_time = float(debounce_ms) / 1000.0
                        try:
                            pin_obj = gpiozero.Button(
                                pin_number, bounce_time=bounce_time, pull_up=pull_up)
                            self.input_pins.append(pin_obj)
                            input_pins_assigned.append(pin_number)
                            self.logger.info(
                                f"Assigned input pin {pin_number} "
                                f"(debounce_ms={debounce_ms})")
                        except Exception as e:
                            self.logger.error(
                                f"Failed to assign input pin {pin_number}: {e}")
                            # Try to clean up and retry once
                            self._cleanup_gpio()
                            try:
                                pin_obj = gpiozero.Button(
                                    pin_number, bounce_time=bounce_time, pull_up=pull_up)
                                self.input_pins.append(pin_obj)
                                input_pins_assigned.append(pin_number)
                                self.logger.info(
                                    f"Successfully assigned input pin {pin_number} after retry")
                            except Exception as e2:
                                self.logger.error(
                                    f"Failed to assign input pin {pin_number} after retry: {e2}")

                    elif pin_type == "pseudorandom":
                        # Create output pin (LED object) with proper error handling
                        try:
                            pin_obj = gpiozero.LED(pin_number)
                            self.output_pins.append(pin_obj)
                            output_pins_assigned.append(pin_number)
                            self._set_output_inactive(pin_obj)
                            self.pseudorandom_pins.append(pin_number)
                            self.logger.info(f"Assigned output pin {pin_number} as pseudorandom (initial state: inactive)")
                        except Exception as e:
                            self.logger.error(f"Failed to assign output pin {pin_number}: {e}")
                            self._cleanup_gpio()
                            try:
                                pin_obj = gpiozero.LED(pin_number)
                                self.output_pins.append(pin_obj)
                                output_pins_assigned.append(pin_number)
                                self._set_output_inactive(pin_obj)
                                self.logger.info(f"Successfully assigned output pin {pin_number} after retry")
                            except Exception as e2:
                                self.logger.error(f"Failed to assign output pin {pin_number} after retry: {e2}")

                    elif pin_type == "experiment_clock":
                        try:
                            pin_obj = gpiozero.LED(pin_number)
                            self.output_pins.append(pin_obj)
                            output_pins_assigned.append(pin_number)
                            self._set_output_inactive(pin_obj)
                            self.experiment_clock_pins.append(pin_number)
                            self.logger.info(f"Assigned output pin {pin_number} as experiment_clock (initial state: inactive)")
                        except Exception as e:
                            self.logger.error(f"Failed to assign output pin {pin_number}: {e}")
                            self._cleanup_gpio()
                            try:
                                pin_obj = gpiozero.LED(pin_number)
                                self.output_pins.append(pin_obj)
                                output_pins_assigned.append(pin_number)
                                self._set_output_inactive(pin_obj)
                                self.logger.info(f"Successfully assigned output pin {pin_number} after retry")
                            except Exception as e2:
                                self.logger.error(f"Failed to assign output pin {pin_number} after retry: {e2}")

                    elif pin_type == "interval_pulse":
                        try:
                            pin_obj = gpiozero.LED(pin_number)
                            self.output_pins.append(pin_obj)
                            output_pins_assigned.append(pin_number)
                            self._set_output_inactive(pin_obj)
                            self.interval_pulse_pins.append(pin_number)
                            self.logger.info(f"Assigned output pin {pin_number} as interval_pulse (initial state: inactive)")
                        except Exception as e:
                            self.logger.error(f"Failed to assign output pin {pin_number}: {e}")
                            self._cleanup_gpio()
                            try:
                                pin_obj = gpiozero.LED(pin_number)
                                self.output_pins.append(pin_obj)
                                output_pins_assigned.append(pin_number)
                                self._set_output_inactive(pin_obj)
                                self.interval_pulse_pins.append(pin_number)
                                self.logger.info(f"Successfully assigned output pin {pin_number} after retry")
                            except Exception as e2:
                                self.logger.error(f"Failed to assign output pin {pin_number} after retry: {e2}")

                    elif pin_type == "experiment_start":
                        # A single delayed pulse fired once, at recording
                        # start -- sugar over interval_pulse(repeat_count=1)
                        # with its own honest mode name (shows as
                        # "experiment_start" in the CSV, not "interval_pulse"
                        # with an inferred repeat count) and a simpler
                        # delay_s/pulse_duration_s-only schema.
                        try:
                            pin_obj = gpiozero.LED(pin_number)
                            self.output_pins.append(pin_obj)
                            output_pins_assigned.append(pin_number)
                            self._set_output_inactive(pin_obj)
                            self.experiment_start_pins.append(pin_number)
                            self.logger.info(
                                f"Assigned output pin {pin_number} as "
                                f"experiment_start (initial state: inactive)")
                        except Exception as e:
                            self.logger.error(
                                f"Failed to assign output pin {pin_number}: {e}")
                            self._cleanup_gpio()
                            try:
                                pin_obj = gpiozero.LED(pin_number)
                                self.output_pins.append(pin_obj)
                                output_pins_assigned.append(pin_number)
                                self._set_output_inactive(pin_obj)
                                self.experiment_start_pins.append(pin_number)
                                self.logger.info(
                                    f"Assigned pin {pin_number} after retry")
                            except Exception as e2:
                                self.logger.error(
                                    f"Pin {pin_number} retry failed: {e2}")

                    elif pin_type == "experiment_marker":
                        # Active from recording start until it stops
                        # (_start_experiment_markers / _end_experiment_markers).
                        try:
                            pin_obj = gpiozero.LED(pin_number)
                            self.output_pins.append(pin_obj)
                            output_pins_assigned.append(pin_number)
                            self._set_output_inactive(pin_obj)
                            self.experiment_marker_pins.append(pin_number)
                            self.logger.info(
                                f"Assigned output pin {pin_number} as "
                                f"experiment_marker (initial state: inactive)")
                        except Exception as e:
                            self.logger.error(
                                f"Failed to assign experiment_marker pin {pin_number}: {e}")

                    elif pin_type == "scheduled":
                        # An output the session protocol (ttl.protocol) owns:
                        # held inactive, driven only by the protocol runner
                        # during a recording; manual pulses are refused then.
                        try:
                            pin_obj = gpiozero.LED(pin_number)
                            self.output_pins.append(pin_obj)
                            output_pins_assigned.append(pin_number)
                            self._set_output_inactive(pin_obj)
                            self.scheduled_pins.append(pin_number)
                            self.logger.info(
                                f"Assigned output pin {pin_number} as scheduled "
                                f"(initial state: inactive)")
                        except Exception as e:
                            self.logger.error(
                                f"Failed to assign scheduled pin {pin_number}: {e}")

                    elif pin_type in (None, "None", "none"):
                        # Plain output pin, held inactive, with no automatic
                        # generator -- for test_pin()/pulse_pin() to drive on
                        # demand without racing a generator thread.
                        try:
                            pin_obj = gpiozero.LED(pin_number)
                            self.output_pins.append(pin_obj)
                            output_pins_assigned.append(pin_number)
                            self._set_output_inactive(pin_obj)
                            self.logger.info(
                                f"Assigned output pin {pin_number} as manual "
                                f"(no generator; initial state: inactive)")
                        except Exception as e:
                            self.logger.error(
                                f"Failed to assign output pin {pin_number}: {e}")
                            self._cleanup_gpio()
                            try:
                                pin_obj = gpiozero.LED(pin_number)
                                self.output_pins.append(pin_obj)
                                output_pins_assigned.append(pin_number)
                                self._set_output_inactive(pin_obj)
                                self.logger.info(
                                    f"Successfully assigned output pin {pin_number} after retry")
                            except Exception as e2:
                                self.logger.error(
                                    f"Failed to assign output pin {pin_number} after retry: {e2}")

                    else:
                        self.logger.warning(f"Unknown pin type '{pin_type}' for pin {pin_number}")

                except ValueError as e:
                    self.logger.error(f"Invalid pin number '{pin_number}': {e}")
                except Exception as e:
                    self.logger.error(f"Error assigning pin {pin_number}: {e}")

            # Update the pin lists for backward compatibility
            self.ttl_input_pins = input_pins_assigned
            self.ttl_output_pins = output_pins_assigned

            # Sync monitoring buffers: add new pins, remove deassigned ones
            all_assigned = set(input_pins_assigned + output_pins_assigned)
            with self.pin_state_lock:
                for pn in all_assigned:
                    if pn not in self.pin_state_buffers:
                        self.pin_state_buffers[pn] = collections.deque(maxlen=self.MONITOR_COLS)
                for pn in list(self.pin_state_buffers.keys()):
                    if pn not in all_assigned:
                        del self.pin_state_buffers[pn]

            self.logger.info(f"Pin assignment complete: {len(self.input_pins)} input pins, {len(self.output_pins)} output pins")

        except Exception as e:
            self.logger.error(f"Error in assign_pins: {e}")


    def _cleanup_gpio(self):
        """Clean up GPIO resources to prevent conflicts"""
        try:
            # Close existing pin factory
            # gpiozero.Device.pin_factory.close()
            # Clean up any gpiozero objects
            for pin_list in [getattr(self, 'input_pins', []), getattr(self, 'output_pins', [])]:
                for pin in pin_list:
                    try:
                        pin.close()
                    except Exception as e:
                        self.logger.debug(f"Failed to close pin {pin}: {e}")
            self.input_pins.clear()
            self.output_pins.clear()
            time.sleep(0.1) # Small delay to ensure cleanup
        except Exception as e:
            self.logger.debug(f"GPIO cleanup error (non-critical): {e}")


    def _start_pin_generators(self):
        """Start experiment clock and pseudorandom generators for all configured pins"""
        try:
            self.logger.info(f"_start_pin_generators: experiment_clock={self.experiment_clock_pins} "
                             f"pseudorandom={self.pseudorandom_pins} "
                             f"interval_pulse={self.interval_pulse_pins} "
                             f"experiment_start={self.experiment_start_pins} "
                             f"output_pins={[p.pin.number for p in self.output_pins]}")

            for pin_number in self.experiment_clock_pins:
                self._start_experiment_clock(pin_number)

            for pin_number in self.pseudorandom_pins:
                self._start_pseudorandom_generator(pin_number)

            for pin_number in self.interval_pulse_pins:
                self._start_interval_pulse(pin_number)

            for pin_number in self.experiment_start_pins:
                self._start_experiment_start(pin_number)

            self._start_experiment_markers()

            self.logger.info(
                f"Started {len(self.experiment_clock_pins)} experiment clock, "
                f"{len(self.pseudorandom_pins)} pseudorandom, "
                f"{len(self.interval_pulse_pins)} interval_pulse, "
                f"{len(self.experiment_start_pins)} experiment_start generators"
            )

        except Exception as e:
            self.logger.error(f"Error starting pin generators: {e}")


    def _stop_pin_generators(self):
        """Stop all pin generators"""
        try:
            # Set recording flag to False to signal threads to stop
            self.is_recording = False
            self._stop_protocol()

            # Give threads a moment to exit naturally and execute finally blocks
            time.sleep(0.1)  # 100ms should be enough for daemon threads to check the flag and cleanup

            # Clear thread references
            self.generator_threads.clear()
            self.logger.info("Stopped all pin generators")

        except Exception as e:
            self.logger.error(f"Error stopping pin generators: {e}")


    def _set_output_active(self, pin_obj) -> None:
        """Drive pin to its electrically active state."""
        active_logic = self.config.get("ttl.active_logic", "active_low")
        if active_logic == "active_low":
            pin_obj.off()   # active = LOW
        else:
            pin_obj.on()    # active = HIGH

    def _set_output_inactive(self, pin_obj) -> None:
        """Drive pin to its electrically inactive (resting) state."""
        active_logic = self.config.get("ttl.active_logic", "active_low")
        if active_logic == "active_low":
            pin_obj.on()    # inactive = HIGH
        else:
            pin_obj.off()   # inactive = LOW

    def _set_all_output_pins_inactive(self):
        """Set all output pins to their resting (inactive) electrical state."""
        try:
            for pin in self.output_pins:
                try:
                    self._set_output_inactive(pin)
                    self.logger.info(f"Set output pin {pin.pin.number} to inactive state")
                except Exception as e:
                    self.logger.error(f"Error setting pin {pin.pin.number} to inactive: {e}")
            self.logger.info(f"Set all {len(self.output_pins)} output pins to inactive state")
        except Exception as e:
            self.logger.error(f"Error setting output pins to inactive: {e}")


    def _start_experiment_clock(self, pin_number):
        """Start experiment clock generator for a specific pin"""
        try:
            # Get pin configuration
            pin_config = self.pin_configs.get(pin_number, {})
            duty_cycle = float(pin_config.get("duty_cycle", 0.5))
            period = float(pin_config.get("period", 1.0))
            self.logger.info(f"Duty cycle for experiment clock {duty_cycle} from config")

            # Find the pin object
            pin_obj = None
            for pin in self.output_pins:
                if pin.pin.number == pin_number:
                    pin_obj = pin
                    break

            if not pin_obj:
                self.logger.error(f"Could not find pin object for experiment clock pin {pin_number}")
                return False

            # Set initial state to active (clock is active as soon as recording begins)
            self._set_output_active(pin_obj)
            self._write_ttl_event(time.time_ns(), pin_number, TTLValue.HIGH)
            self.logger.info(f"Started experiment clock on pin {pin_number} with {duty_cycle} duty cycle")

            # Start generator thread
            thread = threading.Thread(
                target=self._experiment_clock_worker,
                args=(pin_obj, pin_number, duty_cycle, period),
                daemon=True
            )
            thread.start()
            self.generator_threads[pin_number] = thread

            return True

        except Exception as e:
            self.logger.error(f"Error starting experiment clock on pin {pin_number}: {e}")
            return False


    def _experiment_clock_worker(self, pin_obj, pin_number, duty_cycle, period):
        """Worker thread for experiment clock generation"""
        try:
            self.logger.info(f"Experiment clock worker started on pin {pin_number}")

            while self.is_recording:
                # Calculate timing
                high_time = period * duty_cycle
                low_time = period * (1.0 - duty_cycle)

                # Active phase
                self._set_output_active(pin_obj)
                self._write_ttl_event(time.time_ns(), pin_number, TTLValue.HIGH)
                time.sleep(high_time)

                if not self.is_recording:
                    break

                # Inactive phase
                self._set_output_inactive(pin_obj)
                self._write_ttl_event(time.time_ns(), pin_number, TTLValue.LOW)
                time.sleep(low_time)

        except Exception as e:
            self.logger.error(f"Error in experiment clock worker for pin {pin_number}: {e}")
        finally:
            self._set_output_inactive(pin_obj)
            self.logger.info(f"Experiment clock worker stopped for pin {pin_number}, returned to inactive state")


    def _start_pseudorandom_generator(self, pin_number):
        """Start pseudorandom generator for a specific pin"""
        try:
            # Get pin configuration
            pin_config = self.pin_configs.get(pin_number, {})
            min_interval = float(pin_config.get("min_interval", 1.0))
            max_interval = float(pin_config.get("max_interval", 10.0))
            pulse_duration = float(pin_config.get("pulse_duration", 0.01))

            self.logger.info(f"Min interval {min_interval}, max interval {max_interval}, pulse_duration {pulse_duration}")

            # Find the pin object
            pin_obj = None
            for pin in self.output_pins:
                if pin.pin.number == pin_number:
                    pin_obj = pin
                    break

            if not pin_obj:
                self.logger.error(f"Could not find pin object for pseudorandom pin {pin_number}")
                return False

            self.logger.info(f"Started pseudorandom generator on pin {pin_number}")

            # Start generator thread
            thread = threading.Thread(
                target=self._pseudorandom_worker,
                args=(pin_obj, pin_number, min_interval, max_interval, pulse_duration),
                daemon=True
            )
            thread.start()
            self.generator_threads[pin_number] = thread

            return True

        except Exception as e:
            self.logger.error(f"Error starting pseudorandom generator on pin {pin_number}: {e}")
            return False


    def _pseudorandom_worker(self, pin_obj, pin_number, min_interval, max_interval, pulse_duration):
        """Worker thread for pseudorandom pulse generation"""
        try:
            self.logger.info(f"Pseudorandom worker started on pin {pin_number} "
                             f"(min={min_interval}s max={max_interval}s pulse={pulse_duration}s)")
            pulse_count = 0

            while self.is_recording:
                # Uniform distribution: equal probability of any interval in [min, max].
                interval = random.uniform(min_interval, max_interval)
                pulse_count += 1
                self.logger.debug(f"Pseudorandom pin {pin_number} pulse #{pulse_count}: "
                                  f"waiting {interval:.3f}s")

                # Wait for the interval
                time.sleep(interval)

                # Check if still recording
                if not self.is_recording:
                    break

                # Generate pulse: active for pulse_duration, then return to inactive
                self._set_output_active(pin_obj)
                self._write_ttl_event(time.time_ns(), pin_number, TTLValue.HIGH)
                time.sleep(pulse_duration)
                self._set_output_inactive(pin_obj)
                self._write_ttl_event(time.time_ns(), pin_number, TTLValue.LOW)

        except Exception as e:
            self.logger.error(f"Error in pseudorandom worker for pin {pin_number}: {e}")
        finally:
            self._set_output_inactive(pin_obj)
            self.logger.info(f"Pseudorandom worker stopped for pin {pin_number}, returned to inactive state")


    def _start_interval_pulse(self, pin_number):
        """Start interval pulse generator for a specific pin."""
        try:
            pin_config = self.pin_configs.get(pin_number, {})
            interval_s = float(pin_config.get("interval_s", 120.0))
            pulse_duration_s = float(pin_config.get("pulse_duration_s", 0.02))
            repeat_count = int(pin_config.get("repeat_count", 0))

            pin_obj = next((p for p in self.output_pins if p.pin.number == pin_number), None)
            if not pin_obj:
                self.logger.error(f"Could not find pin object for interval_pulse pin {pin_number}")
                return False

            self.logger.info(
                f"Started interval_pulse on pin {pin_number}: "
                f"interval={interval_s}s pulse={pulse_duration_s}s "
                f"repeat={repeat_count or '∞'}"
            )

            thread = threading.Thread(
                target=self._interval_pulse_worker,
                args=(pin_obj, pin_number, interval_s, pulse_duration_s, repeat_count),
                daemon=True,
            )
            thread.start()
            self.generator_threads[pin_number] = thread
            return True

        except Exception as e:
            self.logger.error(f"Error starting interval_pulse on pin {pin_number}: {e}")
            return False


    def _marker_pin_objs(self):
        for pin_number in self.experiment_marker_pins:
            pin_obj = next(
                (p for p in self.output_pins if p.pin.number == pin_number), None)
            if pin_obj is None:
                self.logger.error(
                    f"Could not find pin object for experiment_marker pin {pin_number}")
                continue
            yield pin_number, pin_obj

    def _start_experiment_markers(self):
        """Experiment marker pins go active as the recording starts."""
        for pin_number, pin_obj in self._marker_pin_objs():
            self._set_output_active(pin_obj)
            self._markers_on.add(pin_number)
            self._write_ttl_event(time.time_ns(), pin_number, TTLValue.HIGH)
            self.logger.info(f"Experiment marker on GPIO {pin_number} active")

    def _end_experiment_markers(self):
        """...and inactive as it stops."""
        for pin_number, pin_obj in self._marker_pin_objs():
            if pin_number not in self._markers_on:
                continue
            self._markers_on.discard(pin_number)
            self._set_output_inactive(pin_obj)
            self._write_ttl_event(time.time_ns(), pin_number, TTLValue.LOW)
            self.logger.info(f"Experiment marker on GPIO {pin_number} inactive")

    def _start_experiment_start(self, pin_number):
        """Start the experiment_start generator for a specific pin.

        A single pulse, fired once, delay_s after recording begins -- for
        marking "recording started" on an external system (e.g. an ephys
        rig or a second acquisition PC) without needing that system on the
        same PTP domain. Reuses _interval_pulse_worker directly (it's
        already generic over interval/duration/repeat_count, not tied to
        the "interval_pulse" mode string) with repeat_count hardcoded to 1
        -- delay_s plays the role interval_s does there.
        """
        try:
            pin_config = self.pin_configs.get(pin_number, {})
            delay_s = float(pin_config.get("delay_s", 0.001))
            pulse_duration_s = float(pin_config.get("pulse_duration_s", 0.02))

            pin_obj = next(
                (p for p in self.output_pins if p.pin.number == pin_number), None)
            if not pin_obj:
                self.logger.error(
                    f"Could not find pin object for experiment_start pin {pin_number}")
                return False

            self.logger.info(
                f"Started experiment_start on pin {pin_number}: "
                f"delay={delay_s}s pulse={pulse_duration_s}s")

            thread = threading.Thread(
                target=self._interval_pulse_worker,
                args=(pin_obj, pin_number, delay_s, pulse_duration_s, 1),
                daemon=True,
            )
            thread.start()
            self.generator_threads[pin_number] = thread
            return True

        except Exception as e:
            self.logger.error(
                f"Error starting experiment_start on pin {pin_number}: {e}")
            return False


    def _interval_pulse_worker(self, pin_obj, pin_number, interval_s, pulse_duration_s, repeat_count):
        """Worker thread for interval pulse generation.

        Fires a pulse of *pulse_duration_s* every *interval_s* seconds (onset-to-onset),
        stopping after *repeat_count* pulses (or running until recording ends if repeat_count=0).
        The first pulse fires after the first full interval has elapsed.
        """
        try:
            self.logger.info(
                f"Interval pulse worker started on pin {pin_number} "
                f"(interval={interval_s}s pulse={pulse_duration_s}s repeat={repeat_count or '∞'})"
            )
            delivered = 0
            next_fire = time.monotonic() + interval_s

            while self.is_recording:
                if repeat_count > 0 and delivered >= repeat_count:
                    self.logger.info(f"Interval pulse pin {pin_number}: completed {delivered} pulses, stopping")
                    break

                # Sleep in short chunks so is_recording is checked regularly
                while self.is_recording:
                    remaining = next_fire - time.monotonic()
                    if remaining <= 0:
                        break
                    time.sleep(min(0.05, remaining))

                if not self.is_recording:
                    break
                if repeat_count > 0 and delivered >= repeat_count:
                    break

                self._set_output_active(pin_obj)
                self._write_ttl_event(time.time_ns(), pin_number, TTLValue.HIGH)
                time.sleep(pulse_duration_s)
                self._set_output_inactive(pin_obj)
                self._write_ttl_event(time.time_ns(), pin_number, TTLValue.LOW)

                delivered += 1
                next_fire += interval_s
                self.logger.debug(
                    f"Interval pulse pin {pin_number}: pulse {delivered}"
                    + (f"/{repeat_count}" if repeat_count else "")
                    + f", next in {interval_s}s"
                )

        except Exception as e:
            self.logger.error(f"Error in interval_pulse worker for pin {pin_number}: {e}")
        finally:
            self._set_output_inactive(pin_obj)
            self.logger.info(f"Interval pulse worker stopped for pin {pin_number}, returned to inactive state")


    """Monitoring stream"""

    def _get_electrical_high(self, pin_obj, is_input: bool) -> bool:
        """Return True if the pin is electrically HIGH."""
        active_logic = self.config.get("ttl.active_logic", "active_low")
        if is_input:
            # Button.is_pressed = True when active.
            # active_low: active = LOW → electrical HIGH = not is_pressed
            # active_high: active = HIGH → electrical HIGH = is_pressed
            return not pin_obj.is_pressed if active_logic == "active_low" else pin_obj.is_pressed
        else:
            # LED.is_lit = True when HIGH
            return pin_obj.is_lit

    def _sample_pins(self) -> None:
        """Background thread: poll all pins at MONITOR_HZ, fill state buffers."""
        interval = 1.0 / self.MONITOR_HZ
        while not self.should_stop_monitoring:
            input_pairs  = [(p, True)  for p in self.input_pins]
            output_pairs = [(p, False) for p in self.output_pins]
            with self.pin_state_lock:
                for pin_obj, is_input in input_pairs + output_pairs:
                    pn = pin_obj.pin.number
                    if pn in self.pin_state_buffers:
                        try:
                            self.pin_state_buffers[pn].append(
                                self._get_electrical_high(pin_obj, is_input)
                            )
                        except Exception:
                            self.pin_state_buffers[pn].append(False)
                self._sample_led_strips()
            time.sleep(interval)

    @staticmethod
    def _led_display_bgr(px) -> tuple[int, int, int]:
        """An (r, g, b, w) LED value as a BGR colour for the stream: white
        adds to all three, and a square-root curve so a dim LED (the strips
        often run at a few percent) still shows its hue instead of black."""
        r, g, b, w = (list(px) + [0, 0, 0, 0])[:4]
        def lift(v: int) -> int:
            return int(round(255 * (min(255, max(0, v)) / 255) ** 0.5))
        return (lift(b + w), lift(g + w), lift(r + w))

    def _sample_led_strips(self) -> None:
        """One monitor sample per LED strip (caller holds pin_state_lock):
        the mean display colour of its lit LEDs, None when all are off."""
        strips = dict(getattr(self, "led_strips", {}) or {})
        for name in [n for n in self.led_state_buffers if n not in strips]:
            del self.led_state_buffers[name]
        for name, st in strips.items():
            pixels = list(getattr(st, "pixels", []) or [])
            lit = [p for p in pixels if any(p)]
            buf = self.led_state_buffers.get(name)
            if buf is None:
                buf = self.led_state_buffers[name] = collections.deque(
                    maxlen=self.MONITOR_COLS)
            if not lit:
                buf.append((None, 0.0))
                continue
            cols = [self._led_display_bgr(p) for p in lit]
            mean = tuple(int(sum(c[i] for c in cols) / len(cols)) for i in range(3))
            buf.append((mean, len(lit) / max(1, len(pixels))))

    FIT_KEY = "fit"

    def _render_monitor_key(self, key: str, args) -> bytes | None:
        """/video_feed/fit?w=&h= (and /snapshot/fit.jpg): the monitor drawn
        at w x h px, traces stretched to fill the height."""
        if key != self.FIT_KEY:
            return None
        def px(name, default, lo, hi):
            try:
                return max(lo, min(hi, int(float(args.get(name, default)))))
            except (TypeError, ValueError):
                return default
        return self._render_monitor_frame(px("w", 800, 200, 2400),
                                          px("h", 0, 0, 1400) or None)

    def _render_monitor_frame(self, width: int = 800,
                              height: int | None = None) -> bytes | None:
        """Render a logic-analyser style MJPEG frame for all assigned pins.

        width/height: the picture's size; with a height the traces stretch
        to fill it (text grows a little with them), without one each row is
        its natural height (the plain /video_feed)."""
        try:
            active_logic = self.config.get("ttl.active_logic", "active_low")

            with self.pin_state_lock:
                snapshot = {pn: list(buf) for pn, buf in self.pin_state_buffers.items()}
                led_snapshot = {n: list(b) for n, b in self.led_state_buffers.items()}
            strips = dict(getattr(self, "led_strips", {}) or {})
            led_names = [n for n in sorted(strips) if n in led_snapshot]

            pin_numbers = sorted(snapshot.keys())
            n_pins = len(pin_numbers)

            WIDTH    = int(width)
            PADDING  = 12
            STATE_W  = max(60, min(140, int(WIDTH * 0.14)))   # right-side badge
            GAP_H    = 14
            TRACE_H  = 44
            FS       = 0.40      # header text scale
            n_rows = n_pins + len(led_names)
            if height and n_rows:
                # Fill the given height: traces share what the headers and
                # gaps leave; text grows a little on tall traces.
                fit = (height - PADDING - n_rows * (20 + GAP_H)) / n_rows
                TRACE_H = int(max(16, min(400, fit)))
                FS = max(0.40, min(0.65, 0.40 + (TRACE_H - 44) / 400))
            HEADER_H = int(round(20 * FS / 0.40))
            if height and n_rows:
                TRACE_H = int(max(16, (height - PADDING - n_rows * (HEADER_H + GAP_H)) / n_rows))
            ROW_H    = HEADER_H + TRACE_H + GAP_H

            LED_HIST_H = TRACE_H   # colour over time, as tall as a pin trace
            LED_ROW_H  = HEADER_H + LED_HIST_H + GAP_H

            natural = max(n_pins * ROW_H + len(led_names) * LED_ROW_H + PADDING, 120)
            frame_h = int(height) if height else natural
            frame = np.zeros((max(frame_h, 60), WIDTH, 3), dtype=np.uint8)

            if n_pins == 0 and not led_names:
                cv2.putText(frame, "No pins assigned",
                            (PADDING, 60), cv2.FONT_HERSHEY_SIMPLEX, 0.7, (140, 140, 140), 1)
                _, jpeg = cv2.imencode('.jpg', frame)
                return jpeg.tobytes()

            trace_x0 = PADDING
            trace_x1 = WIDTH - STATE_W - PADDING
            trace_w  = trace_x1 - trace_x0

            ACTIVE_COL   = (0, 200, 80)   # green  (BGR)
            INACTIVE_COL = (65, 65, 65)

            for idx, pin_num in enumerate(pin_numbers):
                cfg  = self.pin_configs.get(pin_num, {})
                desc = cfg.get("label") or cfg.get("description") or ""
                buf  = snapshot[pin_num]

                y0 = PADDING // 2 + idx * ROW_H

                # Current state
                elec_high = buf[-1] if buf else False
                is_active = elec_high if active_logic == "active_high" else not elec_high

                # ── Header ────────────────────────────────────────────────
                # Name first (it tells the user more than the GPIO number),
                # as on the TTL card. OpenCV's Hershey font draws ASCII only.
                parts = [_use_name(cfg).upper(), f"GPIO {pin_num}"]
                if desc:
                    parts.insert(0, str(desc).encode("ascii", "replace").decode())
                cv2.putText(frame, "  |  ".join(parts),
                            (trace_x0, y0 + int(HEADER_H * 0.7)),
                            cv2.FONT_HERSHEY_SIMPLEX, FS, (180, 180, 180), 1,
                            cv2.LINE_AA)

                # ── Waveform ──────────────────────────────────────────────
                ty0  = y0 + HEADER_H
                ty1  = ty0 + TRACE_H
                ymid = (ty0 + ty1) // 2
                inset = max(3, min(10, TRACE_H // 7))
                yhi  = ty0 + inset
                ylo  = ty1 - inset

                # Background and border
                cv2.rectangle(frame, (trace_x0, ty0), (trace_x1, ty1), (22, 22, 22), -1)
                cv2.rectangle(frame, (trace_x0, ty0), (trace_x1, ty1), (55, 55, 55),  1)
                cv2.line(frame, (trace_x0, ymid), (trace_x1, ymid), (38, 38, 38), 1)

                if buf:
                    N = len(buf)
                    px_per = trace_w / N

                    prev_y = yhi if buf[0] else ylo
                    prev_x = trace_x0

                    for i, high in enumerate(buf):
                        cur_y = yhi if high else ylo
                        cur_x = trace_x0 + int((i + 1) * px_per)
                        seg_active = high if active_logic == "active_high" else not high
                        col = ACTIVE_COL if seg_active else INACTIVE_COL

                        cv2.line(frame, (prev_x, prev_y), (cur_x, prev_y), col, 2)
                        if cur_y != prev_y:
                            cv2.line(frame, (cur_x, prev_y), (cur_x, cur_y), col, 2)
                        prev_y = cur_y
                        prev_x = cur_x

                # ── State badge ───────────────────────────────────────────
                bx0 = WIDTH - STATE_W
                bx1 = WIDTH - PADDING // 2
                badge_col = ACTIVE_COL if is_active else INACTIVE_COL
                cv2.rectangle(frame, (bx0, ty0), (bx1, ty1), badge_col, -1)
                badge_txt = "ACTIVE" if is_active else "IDLE"
                (tw, th), _ = cv2.getTextSize(badge_txt, cv2.FONT_HERSHEY_SIMPLEX, FS + 0.05, 1)
                cv2.putText(frame, badge_txt,
                            (bx0 + (bx1 - bx0 - tw) // 2, ty0 + (TRACE_H + th) // 2),
                            cv2.FONT_HERSHEY_SIMPLEX, FS + 0.05, (0, 0, 0), 1, cv2.LINE_AA)

                # ── Row separator ─────────────────────────────────────────
                if idx < n_pins - 1:
                    sep_y = ty1 + GAP_H // 2
                    cv2.line(frame, (0, sep_y), (WIDTH, sep_y), (45, 45, 45), 1)

            self._render_led_rows(frame, strips, led_names, led_snapshot,
                                  y_start=PADDING // 2 + n_pins * ROW_H,
                                  width=WIDTH, padding=PADDING, state_w=STATE_W,
                                  header_h=HEADER_H, hist_h=LED_HIST_H,
                                  row_h=LED_ROW_H,
                                  sep_first=n_pins > 0, fs=FS)

            _, jpeg = cv2.imencode('.jpg', frame, [cv2.IMWRITE_JPEG_QUALITY, 85])
            return jpeg.tobytes()

        except Exception as e:
            self.logger.error(f"TTL frame render error: {e}")
            return None

    def _render_led_rows(self, frame, strips, names, snapshot, *, y_start, width,
                         padding, state_w, header_h, hist_h, row_h,
                         sep_first, fs: float = 0.40) -> None:
        """LED strip rows under the pin traces: a header, the strip's colour
        over the window (lit LEDs' mean; bar height = share lit) and a swatch
        of the current colour."""
        x0 = padding
        x1 = width - state_w - padding
        span = x1 - x0
        for idx, name in enumerate(names):
            st = strips[name]
            buf = snapshot.get(name) or []
            y0 = y_start + idx * row_h
            if idx > 0 or sep_first:
                cv2.line(frame, (0, y0 - 4), (width, y0 - 4), (45, 45, 45), 1)
            pixels = list(getattr(st, "pixels", []) or [])
            n_lit = sum(1 for p in pixels if any(p))
            parts = [str(getattr(st, "label", "") or name), "LED STRIP",
                     f"{n_lit}/{len(pixels)} lit"]
            text = "  |  ".join(parts).encode("ascii", "replace").decode()
            cv2.putText(frame, text, (x0, y0 + int(header_h * 0.7)),
                        cv2.FONT_HERSHEY_SIMPLEX, fs, (180, 180, 180), 1, cv2.LINE_AA)

            hy0 = y0 + header_h
            hy1 = hy0 + hist_h
            cv2.rectangle(frame, (x0, hy0), (x1, hy1), (22, 22, 22), -1)
            if buf:
                n = len(buf)
                for i, (col, frac) in enumerate(buf):
                    if col is None:
                        continue
                    cx0 = x0 + int(i * span / n)
                    cx1 = max(cx0 + 1, x0 + int((i + 1) * span / n))
                    top = hy1 - max(3, int(round(hist_h * max(frac, 0.1))))
                    cv2.rectangle(frame, (cx0, top), (cx1 - 1, hy1 - 1), col, -1)
            cv2.rectangle(frame, (x0, hy0), (x1, hy1), (55, 55, 55), 1)

            # Current colour swatch, like a pin's state badge.
            bx0 = width - state_w
            bx1 = width - padding // 2
            cur = buf[-1][0] if buf else None
            cv2.rectangle(frame, (bx0, hy0), (bx1, hy1), cur or (65, 65, 65), -1)
            label = "OFF" if cur is None else "ON"
            ink = (0, 0, 0) if cur is not None and sum(cur) > 300 else (230, 230, 230)
            (tw, th), _ = cv2.getTextSize(label, cv2.FONT_HERSHEY_SIMPLEX, fs + 0.05, 1)
            cv2.putText(frame, label, (bx0 + (bx1 - bx0 - tw) // 2, (hy0 + hy1 + th) // 2),
                        cv2.FONT_HERSHEY_SIMPLEX, fs + 0.05, ink, 1, cv2.LINE_AA)

    def start_streaming(self) -> bool:
        """Start the MJPEG monitoring stream and pin sampling thread."""
        try:
            if self.is_streaming:
                self.logger.warning("TTL monitoring stream already running")
                return False

            port = self.config.get("monitoring.port", 8082)
            self.should_stop_monitoring = False

            self.monitor_sample_thread = threading.Thread(
                target=self._sample_pins,
                daemon=True,
                name="ttl-monitor-sampler"
            )
            self.monitor_sample_thread.start()

            self.is_streaming = self.monitor_stream.start(port)
            if self.is_streaming:
                self.logger.info(
                    f"TTL monitoring stream started — "
                    f"http://{getattr(self.network, 'ip', '?')}:{port}/video_feed"
                )
            return self.is_streaming

        except Exception as e:
            self.logger.error(f"Error starting TTL monitoring stream: {e}")
            return False

    def stop_streaming(self) -> bool:
        """Stop the MJPEG monitoring stream."""
        try:
            if not self.is_streaming:
                return False

            self.should_stop_monitoring = True

            if self.monitor_sample_thread:
                self.monitor_sample_thread.join(timeout=2)
                self.monitor_sample_thread = None

            self.monitor_stream.stop()

            self.is_streaming = False
            self.logger.info("TTL monitoring stream stopped")
            return True

        except Exception as e:
            self.logger.error(f"Error stopping TTL monitoring stream: {e}")
            return False

    def start(self) -> bool:
        """Start the TTL module."""
        try:
            if not super().start():
                return False
            self.start_streaming()
            return True
        except Exception as e:
            self.logger.error(f"Error starting TTL module: {e}")
            return False

    def stop(self) -> bool:
        """Stop the TTL module."""
        try:
            if self.is_streaming:
                self.stop_streaming()
            return super().stop()
        except Exception as e:
            self.logger.error(f"Error stopping TTL module: {e}")
            return False

    def cleanup(self):
        """Clean up TTL module resources"""
        try:
            self.logger.info("Cleaning up TTL module resources")

            # Cancel any in-progress pin tests
            self._stop_all_pin_tests()

            # Stop recording if active
            if self.is_recording:
                self.stop_recording()

            # Stop all pin generators
            self._stop_pin_generators()

            # Return all output pins to inactive state before cleanup
            for pin in self.output_pins:
                try:
                    self._set_output_inactive(pin)
                except:  # noqa: E722 -- best-effort during cleanup
                    pass
            self._stop_led_test()
            self._close_led_strips()

            # Clear pin lists
            self.input_pins.clear()
            self.output_pins.clear()

            # Clean up GPIO
            self._cleanup_gpio()

            self.logger.info("TTL module cleanup complete")

        except Exception as e:
            self.logger.error(f"Error during cleanup: {e}")

    def __del__(self):
        """Destructor to ensure cleanup"""
        try:
            self.cleanup()
        except:  # noqa: E722 -- __del__ must never raise
            pass


def main():
    ttl = TTLModule()
    ttl.start()
    # Keep running until interrupted
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        print("\nShutting down...")
        ttl.stop()


if __name__ == '__main__':
    main()
