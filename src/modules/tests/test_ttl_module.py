"""
Tests for src/modules/variants/ttl/ttl_module.py.

TTLModule.__init__ builds a real Config, GPIO pins (gpiozero) and an
MJPEGStreamServer, so every test constructs via TTLModule.__new__ (same
pattern as test_rfid_module.py / test_camera_base.py) and sets only the
attributes the method under test touches. assign_pins() is exercised for
real (it's pure dispatch logic once gpiozero.Button/LED are patched to
MagicMocks), rather than hand-building pin_configs, so the debounce_ms
wiring and the "None"-mode manual-output-pin path are covered end to end.
"""

import threading
from unittest.mock import MagicMock, call, patch

import pytest

from src.modules.variants.ttl.ttl_module import TTLModule, TTLValue


def _make_ttl(**attrs) -> TTLModule:
    m = TTLModule.__new__(TTLModule)
    m.logger = MagicMock()
    m.output_pins = []
    m.input_pins = []
    m.pin_configs = {}
    m.experiment_clock_pins = []
    m.pseudorandom_pins = []
    m.interval_pulse_pins = []
    m.experiment_start_pins = []
    m.experiment_marker_pins = []
    m._markers_on = set()
    m.scheduled_pins = []
    m._protocol_status = {"running": False}
    m._protocol_error = None
    m.generator_threads = {}
    m.pin_state_buffers = {}
    m.pin_state_lock = threading.Lock()
    m.MONITOR_COLS = 500
    m.is_recording = False
    m._ttl_file_handle = None
    m._ttl_file_lock = threading.RLock()
    m._pin_test_stop_flags = {}
    m.config = MagicMock()
    m.facade = MagicMock()
    m.communication = MagicMock()
    m.communication.controller_ip = "10.0.0.1"
    for k, v in attrs.items():
        setattr(m, k, v)
    return m


def _cfg(pins: dict, active_logic: str = "active_low"):
    """MagicMock config.get side_effect covering ttl.pins / ttl.active_logic."""
    def _get(key, default=None):
        if key == "ttl.pins":
            return pins
        if key == "ttl.active_logic":
            return active_logic
        return default
    return _get


# ---------------------------------------------------------------------------
# assign_pins: debounce_ms wiring + the "None"/manual-output-pin mode
# ---------------------------------------------------------------------------

class TestAssignPinsDebounce:
    def test_debounce_ms_reaches_bounce_time(self):
        m = _make_ttl()
        m.config.get.side_effect = _cfg({"4": {"mode": "input", "debounce_ms": 50}})
        with patch("src.modules.variants.ttl.ttl_module.gpiozero") as gz:
            gz.Button.return_value = MagicMock()
            m.assign_pins()
        gz.Button.assert_called_once_with(4, bounce_time=0.05, pull_up=True)

    def test_missing_debounce_ms_defaults_to_zero(self):
        """Preserves the prior hardcoded bounce_time=0 when the key is absent."""
        m = _make_ttl()
        m.config.get.side_effect = _cfg({"5": {"mode": "input"}})
        with patch("src.modules.variants.ttl.ttl_module.gpiozero") as gz:
            gz.Button.return_value = MagicMock()
            m.assign_pins()
        gz.Button.assert_called_once_with(5, bounce_time=0.0, pull_up=True)

    def test_active_high_disables_pull_up(self):
        m = _make_ttl()
        m.config.get.side_effect = _cfg(
            {"6": {"mode": "input", "debounce_ms": 10}}, active_logic="active_high")
        with patch("src.modules.variants.ttl.ttl_module.gpiozero") as gz:
            gz.Button.return_value = MagicMock()
            m.assign_pins()
        gz.Button.assert_called_once_with(6, bounce_time=0.01, pull_up=False)


class TestAssignPinsManualOutputMode:
    """mode "None" (or an absent/None mode on an otherwise-output pin) is a
    plain output pin with no generator -- for test_pin()/pulse_pin()."""

    @pytest.mark.parametrize("mode_value", ["None", "none", None])
    def test_registers_as_output_with_no_generator(self, mode_value):
        m = _make_ttl()
        m.config.get.side_effect = _cfg({"19": {"mode": mode_value}})
        with patch("src.modules.variants.ttl.ttl_module.gpiozero") as gz:
            gz.LED.return_value = MagicMock()
            m.assign_pins()
        assert len(m.output_pins) == 1
        assert 19 in m.pin_configs
        assert m.experiment_clock_pins == []
        assert m.pseudorandom_pins == []
        assert m.interval_pulse_pins == []

    def test_generator_modes_still_tracked(self):
        m = _make_ttl()
        m.config.get.side_effect = _cfg({
            "19": {"mode": "experiment_clock"},
            "26": {"mode": "pseudorandom"},
            "27": {"mode": "interval_pulse"},
            "22": {"mode": "experiment_start"},
        })
        with patch("src.modules.variants.ttl.ttl_module.gpiozero") as gz:
            gz.LED.return_value = MagicMock()
            m.assign_pins()
        assert m.experiment_clock_pins == [19]
        assert m.pseudorandom_pins == [26]
        assert m.interval_pulse_pins == [27]
        assert m.experiment_start_pins == [22]


# ---------------------------------------------------------------------------
# experiment_start: a single delayed pulse fired once at recording start
# ---------------------------------------------------------------------------

class TestExperimentStart:
    def test_reuses_interval_pulse_worker_with_repeat_one(self):
        pin_obj = MagicMock()
        pin_obj.pin.number = 22
        m = _make_ttl(
            pin_configs={22: {"mode": "experiment_start", "delay_s": 3.0,
                               "pulse_duration_s": 0.05}},
            output_pins=[pin_obj],
        )
        with patch(
            "src.modules.variants.ttl.ttl_module.threading.Thread"
        ) as thread_cls:
            thread_obj = MagicMock()
            thread_cls.return_value = thread_obj
            result = m._start_experiment_start(22)

        assert result is True
        thread_cls.assert_called_once()
        _, kwargs = thread_cls.call_args
        assert kwargs["target"] == m._interval_pulse_worker
        assert kwargs["args"] == (pin_obj, 22, 3.0, 0.05, 1)
        thread_obj.start.assert_called_once()
        assert m.generator_threads[22] is thread_obj

    def test_missing_pin_object_fails_cleanly(self):
        m = _make_ttl(pin_configs={22: {"mode": "experiment_start"}}, output_pins=[])
        assert m._start_experiment_start(22) is False

    def test_defaults_when_config_keys_absent(self):
        pin_obj = MagicMock()
        pin_obj.pin.number = 22
        m = _make_ttl(
            pin_configs={22: {"mode": "experiment_start"}},
            output_pins=[pin_obj],
        )
        with patch(
            "src.modules.variants.ttl.ttl_module.threading.Thread"
        ) as thread_cls:
            thread_cls.return_value = MagicMock()
            m._start_experiment_start(22)
        _, kwargs = thread_cls.call_args
        # delay_s default 0.001, pulse_duration_s default 0.02, repeat=1
        assert kwargs["args"] == (pin_obj, 22, 0.001, 0.02, 1)


# ---------------------------------------------------------------------------
# _check_recording_alive
# ---------------------------------------------------------------------------

class TestCheckRecordingAlive:
    def test_not_recording_is_always_healthy(self):
        dead = MagicMock(is_alive=lambda: False)
        m = _make_ttl(is_recording=False, generator_threads={1: dead})
        assert m._check_recording_alive() == (True, None)

    def test_recording_with_live_generators_is_healthy(self):
        alive = MagicMock()
        alive.is_alive.return_value = True
        m = _make_ttl(is_recording=True, generator_threads={19: alive, 26: alive})
        assert m._check_recording_alive() == (True, None)

    def test_recording_with_no_generator_pins_is_healthy(self):
        """Input-only recordings (no output/generator pins configured)."""
        m = _make_ttl(is_recording=True, generator_threads={})
        assert m._check_recording_alive() == (True, None)

    def test_dead_generator_thread_reported(self):
        alive = MagicMock()
        alive.is_alive.return_value = True
        dead = MagicMock()
        dead.is_alive.return_value = False
        m = _make_ttl(is_recording=True, generator_threads={19: alive, 26: dead})
        ok, detail = m._check_recording_alive()
        assert ok is False
        assert "26" in detail

    def test_finite_interval_pulse_finishing_is_not_a_fault(self):
        """A repeat_count > 0 interval_pulse pin (e.g. a single delayed
        "recording started" marker, or any bounded burst) is *supposed* to
        finish and its thread exit once it's delivered its configured
        pulses -- see _interval_pulse_worker's own break condition. That's
        success, not a crash."""
        finished = MagicMock(is_alive=lambda: False)
        m = _make_ttl(
            is_recording=True,
            generator_threads={19: finished},
            pin_configs={19: {"mode": "interval_pulse", "repeat_count": 1}},
        )
        assert m._check_recording_alive() == (True, None)

    def test_infinite_interval_pulse_dying_is_still_a_fault(self):
        """repeat_count == 0 means "run until the recording stops" -- that
        thread dying early is a real fault, same as any other generator."""
        dead = MagicMock(is_alive=lambda: False)
        m = _make_ttl(
            is_recording=True,
            generator_threads={19: dead},
            pin_configs={19: {"mode": "interval_pulse", "repeat_count": 0}},
        )
        ok, detail = m._check_recording_alive()
        assert ok is False
        assert "19" in detail

    def test_other_modes_dying_are_still_a_fault(self):
        """experiment_clock/pseudorandom are infinite for the life of the
        recording -- only interval_pulse gets the finite-completion pass."""
        dead = MagicMock(is_alive=lambda: False)
        m = _make_ttl(
            is_recording=True,
            generator_threads={19: dead},
            pin_configs={19: {"mode": "experiment_clock"}},
        )
        ok, detail = m._check_recording_alive()
        assert ok is False
        assert "19" in detail

    def test_experiment_start_finishing_is_not_a_fault(self):
        """experiment_start always fires exactly one pulse (repeat_count
        hardcoded to 1) -- its thread finishing is success, not a crash,
        with no repeat_count field needed in config to signal that."""
        finished = MagicMock(is_alive=lambda: False)
        m = _make_ttl(
            is_recording=True,
            generator_threads={22: finished},
            pin_configs={22: {"mode": "experiment_start"}},
        )
        assert m._check_recording_alive() == (True, None)


# ---------------------------------------------------------------------------
# pulse_pin
# ---------------------------------------------------------------------------

def _output_pin(number: int):
    p = MagicMock()
    p.pin.number = number
    return p


class TestTestPinExperimentStart:
    """test_pin()'s bench-test replay of the experiment_start mode --
    the actual generator-dispatch logic is covered by TestExperimentStart;
    this just confirms the mode-faithful test path exists and drives the
    pin (a single active pulse after the delay, not a repeating train)."""

    def test_dispatches_and_fires_one_pulse(self):
        pin_obj = MagicMock()
        pin_obj.pin.number = 19
        m = _make_ttl(
            pin_configs={19: {"mode": "experiment_start", "delay_s": 0.01,
                               "pulse_duration_s": 0.02}},
            output_pins=[pin_obj],
        )
        m.config.get.side_effect = lambda k, d=None: d  # "active_low" default

        result = m.test_pin(19, duration=0.5)

        assert result["result"] == "success"
        assert "experiment_start" in result["message"]
        # Wait for the background thread itself rather than a fixed sleep: on
        # a loaded CI runner 0.15 s wasn't always enough, and a thread left
        # running leaked its time.sleep calls into the next test's patch
        # (TestPulsePin "sleep called 5 times").
        for t in [t for t in threading.enumerate() if t.name == "test-pin-19"]:
            t.join(timeout=5)
            assert not t.is_alive()
        # active_low: active = off(), inactive = on() -- one of each.
        pin_obj.off.assert_called_once()
        pin_obj.on.assert_called_once()


class TestPulsePin:
    def test_unconfigured_pin_errors(self):
        m = _make_ttl()
        result = m.pulse_pin(99)
        assert result["result"] == "error"
        assert "not configured" in result["message"]

    def test_non_output_pin_errors(self):
        """A configured input pin has no entry in output_pins."""
        m = _make_ttl(pin_configs={4: {"mode": "input"}})
        result = m.pulse_pin(4)
        assert result["result"] == "error"
        assert "not an output pin" in result["message"]

    def test_pin_driven_by_live_generator_is_refused(self):
        gen = MagicMock()
        gen.is_alive.return_value = True
        m = _make_ttl(
            pin_configs={19: {"mode": "experiment_clock"}},
            output_pins=[_output_pin(19)],
            generator_threads={19: gen},
        )
        result = m.pulse_pin(19)
        assert result["result"] == "error"
        assert "experiment_clock" in result["message"]

    def test_stale_dead_generator_does_not_block(self):
        dead = MagicMock()
        dead.is_alive.return_value = False
        m = _make_ttl(
            pin_configs={19: {"mode": "None", "description": "marker"}},
            output_pins=[_output_pin(19)],
            generator_threads={19: dead},
        )
        m._ttl_file_handle = MagicMock()
        with patch("src.modules.variants.ttl.ttl_module.time.sleep"), \
             patch("src.modules.variants.ttl.ttl_module.time.time_ns",
                   side_effect=[1_000, 2_000]):
            result = m.pulse_pin(19, duration_ms=20)
        assert result["result"] == "success"

    def test_drives_active_then_inactive_and_reports_edges(self):
        pin_obj = _output_pin(19)
        m = _make_ttl(
            pin_configs={19: {"mode": "None", "description": "marker"}},
            output_pins=[pin_obj],
        )
        m._ttl_file_handle = MagicMock()
        with patch("src.modules.variants.ttl.ttl_module.time.sleep") as sleep_mock, \
             patch("src.modules.variants.ttl.ttl_module.time.time_ns",
                   side_effect=[1_000_000, 2_000_000]):
            result = m.pulse_pin(19, duration_ms=20)

        assert result == {
            "result": "success",
            "pin": 19,
            "duration_ms": 20.0,
            "onset_ns": 1_000_000,
            "offset_ns": 2_000_000,
        }
        # active_low default: active = off(), inactive = on()
        pin_obj.off.assert_called_once()
        pin_obj.on.assert_called_once()
        # time.sleep is patched process-wide, so count only this pulse's call
        # (another test's leftover thread must not be able to fail this one).
        assert sleep_mock.call_args_list.count(call(0.02)) == 1

        written = [c.args[0] for c in m._ttl_file_handle.write.call_args_list]
        assert len(written) == 2
        assert written[0].startswith("1000000,19,None,TTLValue.HIGH,marker [api]")
        assert written[1].startswith("2000000,19,None,TTLValue.LOW,marker [api]")

    def test_duration_clamped_to_max(self):
        pin_obj = _output_pin(19)
        m = _make_ttl(
            pin_configs={19: {"mode": "None"}},
            output_pins=[pin_obj],
        )
        m._ttl_file_handle = MagicMock()
        # Patching ttl_module.time.sleep patches the shared time module, so a
        # background thread left by another test can sleep through the mock
        # (CI flaked with "called 5 times"). Count only this thread's sleeps.
        me = threading.get_ident()
        mine = []

        def _sleep(seconds):
            if threading.get_ident() == me:
                mine.append(seconds)

        with patch("src.modules.variants.ttl.ttl_module.time.sleep", side_effect=_sleep), \
             patch("src.modules.variants.ttl.ttl_module.time.time_ns",
                   side_effect=[0, 1]):
            result = m.pulse_pin(19, duration_ms=999_999)
        assert result["duration_ms"] == TTLModule._MAX_PULSE_MS
        assert mine == [TTLModule._MAX_PULSE_MS / 1000.0]


# ---------------------------------------------------------------------------
# _write_ttl_event: source tag + missing-description handling
# ---------------------------------------------------------------------------

class TestWriteTtlEvent:
    def test_no_source_matches_prior_format(self):
        m = _make_ttl(pin_configs={4: {"mode": "input", "description": "lever"}})
        m._ttl_file_handle = MagicMock()
        m._write_ttl_event(123, 4, TTLValue.LOW)
        line = m._ttl_file_handle.write.call_args.args[0]
        assert line == "123,4,input,TTLValue.LOW,lever,marker_in\n"

    def test_missing_description_writes_empty_not_literal_none(self):
        m = _make_ttl(pin_configs={4: {"mode": "input"}})
        m._ttl_file_handle = MagicMock()
        m._write_ttl_event(123, 4, TTLValue.LOW)
        line = m._ttl_file_handle.write.call_args.args[0]
        assert line == "123,4,input,TTLValue.LOW,,marker_in\n"

    def test_source_appended_to_description(self):
        m = _make_ttl(pin_configs={19: {"mode": "None", "description": "marker"}})
        m._ttl_file_handle = MagicMock()
        m._write_ttl_event(1, 19, TTLValue.HIGH, source="api")
        line = m._ttl_file_handle.write.call_args.args[0]
        assert line == "1,19,None,TTLValue.HIGH,marker [api],manual\n"

    def test_source_with_no_description(self):
        m = _make_ttl(pin_configs={19: {"mode": "None"}})
        m._ttl_file_handle = MagicMock()
        m._write_ttl_event(1, 19, TTLValue.HIGH, source="api")
        line = m._ttl_file_handle.write.call_args.args[0]
        assert line == "1,19,None,TTLValue.HIGH,[api],manual\n"


class TestPinRoleColumn:
    """plans/ttl-applications-ephys-sync.md: the role travels with the data."""

    def test_role_written_as_last_column(self):
        m = _make_ttl(pin_configs={26: {"mode": "pseudorandom", "role": "sync",
                                        "channel": 1}})
        m._ttl_file_handle = MagicMock()
        m._write_ttl_event(5, 26, TTLValue.HIGH)
        assert m._ttl_file_handle.write.call_args.args[0] == \
            "5,26,pseudorandom,TTLValue.HIGH,,sync\n"

    def test_header_has_pin_role(self, tmp_path):
        m = _make_ttl()
        path = tmp_path / "t.csv"
        m._open_ttl_file(str(path))
        m._close_ttl_event_file()
        assert path.read_text().splitlines()[0].endswith(",pin_description,pin_role")


class TestCheckTtlApplication:
    def _module(self, ttl):
        m = _make_ttl()
        m.config.get.side_effect = lambda k, d=None: ttl if k == "ttl" else d
        return m

    def test_mixed_without_roles_is_fine(self):
        ok, msg = self._module({"pins": {"19": {"mode": "experiment_clock"}}}
                               )._check_ttl_application()
        assert ok and "General TTL" in msg

    def test_two_sync_lines_are_a_problem(self):
        ok, msg = self._module({"pins": {
            "19": {"mode": "pseudorandom", "system": "open_ephys"},
            "26": {"mode": "pseudorandom"}}}
        )._check_ttl_application()
        assert not ok and "at most 1" in msg and msg.startswith("Ephys sync")

    def test_ephys_sync_ok(self):
        ok, _ = self._module({"application": "ephys_sync", "pins": {
            "26": {"mode": "pseudorandom", "role": "sync", "channel": 1}}}
        )._check_ttl_application()
        assert ok


# ---------------------------------------------------------------------------
# _send_edge_status: input edges pushed live to the controller
# ---------------------------------------------------------------------------

class TestSendEdgeStatus:
    def test_low_edge_sends_status_and_writes_csv(self):
        pin_obj = MagicMock()
        pin_obj.pin.number = 4
        m = _make_ttl(pin_configs={4: {"mode": "input", "description": "lever"}})
        m._ttl_file_handle = MagicMock()

        with patch(
            "src.modules.variants.ttl.ttl_module.time.time_ns", return_value=1_000
        ):
            m._handle_input_pin_low(pin_obj)

        line = m._ttl_file_handle.write.call_args.args[0]
        assert line == "1000,4,input,TTLValue.LOW,lever,marker_in\n"
        m.communication.send_status.assert_called_once_with({
            "type": "ttl_edge",
            "pin": 4,
            "state": "LOW",
            "mode": "input",
            "description": "lever",
            "timestamp_ns": 1_000,
        })

    def test_high_edge_sends_status(self):
        pin_obj = MagicMock()
        pin_obj.pin.number = 4
        m = _make_ttl(pin_configs={4: {"mode": "input"}})
        m._ttl_file_handle = MagicMock()

        with patch(
            "src.modules.variants.ttl.ttl_module.time.time_ns", return_value=2_000
        ):
            m._handle_input_pin_high(pin_obj)

        sent = m.communication.send_status.call_args.args[0]
        assert sent["state"] == "HIGH"
        assert sent["timestamp_ns"] == 2_000
        assert sent["description"] == ""  # missing key -> "" not None

    def test_no_controller_no_status_sent(self):
        pin_obj = MagicMock()
        pin_obj.pin.number = 4
        m = _make_ttl(pin_configs={4: {"mode": "input"}})
        m._ttl_file_handle = MagicMock()
        m.communication.controller_ip = None

        m._handle_input_pin_low(pin_obj)

        m.communication.send_status.assert_not_called()

    def test_generator_pulses_do_not_send_edge_status(self):
        """_send_edge_status is only wired into the input-pin callbacks --
        generator-driven pulses go through _write_ttl_event directly and
        must not also flood the ZMQ status channel."""
        m = _make_ttl(pin_configs={19: {"mode": "experiment_clock"}})
        m._ttl_file_handle = MagicMock()
        m._write_ttl_event(1, 19, TTLValue.HIGH)
        m.communication.send_status.assert_not_called()


# ---------------------------------------------------------------------------
# Segment-rotation lock: no event dropped racing _start_next_recording_segment
# ---------------------------------------------------------------------------

class TestSegmentRotationLock:
    def test_lock_is_reentrant_rlock(self):
        m = _make_ttl()
        assert isinstance(m._ttl_file_lock, type(threading.RLock()))

    def test_rotation_closes_stages_and_reopens(self, tmp_path):
        m = _make_ttl(pin_configs={19: {"mode": "None"}})
        first = str(tmp_path / "seg0.csv")
        second = str(tmp_path / "seg1.csv")
        m._get_ttl_filename = MagicMock(return_value=second)
        m._open_ttl_file(first)
        m.current_ttl_events_filename = first

        m._start_next_recording_segment()

        m.facade.stage_file_for_export.assert_called_once_with(first)
        m.facade.add_session_file.assert_called_once_with(second)
        assert m.current_ttl_events_filename == second
        assert m._ttl_file_handle is not None
        m._ttl_file_handle.close()

    def test_no_event_lost_racing_concurrent_rotation(self, tmp_path):
        """Regression test for the TOCTOU this session's plan flagged:
        hammer _write_ttl_event from one thread while another repeatedly
        rotates the segment file, and confirm every single write lands in
        *some* file -- none silently dropped because _ttl_file_handle was
        briefly None, and no exception from writing to a closed handle."""
        m = _make_ttl(pin_configs={19: {"mode": "None"}})
        seg_counter = iter(range(10_000))
        m._get_ttl_filename = MagicMock(
            side_effect=lambda: str(tmp_path / f"seg{next(seg_counter)}.csv"))
        first = str(tmp_path / "seg_start.csv")
        m._open_ttl_file(first)
        m.current_ttl_events_filename = first

        n_writes = 500
        errors = []

        def writer():
            try:
                for i in range(n_writes):
                    m._write_ttl_event(i, 19, TTLValue.HIGH)
            except Exception as exc:  # pragma: no cover -- fails the test below
                errors.append(exc)

        def rotator():
            try:
                for _ in range(50):
                    m._start_next_recording_segment()
            except Exception as exc:  # pragma: no cover
                errors.append(exc)

        t_write = threading.Thread(target=writer)
        t_rotate = threading.Thread(target=rotator)
        t_write.start()
        t_rotate.start()
        t_write.join(timeout=30)
        t_rotate.join(timeout=30)

        assert not errors, f"exception(s) during concurrent write/rotate: {errors}"
        m._close_ttl_event_file()

        total_rows = 0
        for csv_file in tmp_path.glob("*.csv"):
            with open(csv_file) as f:
                total_rows += sum(1 for line in f) - 1  # minus header
        assert total_rows == n_writes


# ---------------------------------------------------------------------------
# Session protocol: scheduled pins + runner (plans/session-protocol.md)
# ---------------------------------------------------------------------------

import json  # noqa: E402 -- section-local import for the protocol tests
import time  # noqa: E402


def _protocol_ttl(tmp_path, protocol, pins=(17, 22), start_at=None, session="sessA"):
    """A TTL module with scheduled output pins, a real CSV in tmp_path and
    the session's protocol set; recording folder <tmp>/recordings/pending so the
    resume state file lands in tmp_path."""
    pin_objs = [_output_pin(p) for p in pins]
    m = _make_ttl(
        pin_configs={p: {"mode": "scheduled"} for p in pins},
        output_pins=pin_objs,
        scheduled_pins=list(pins),
        _protocol_thread=None,
        _protocol_stop=threading.Event(),
        _protocol_status={"running": False},
        _protocol_error=None,
        module_id="ttl_test",
    )
    values = {"ttl.active_logic": "active_high"}
    m.config.get.side_effect = lambda k, d=None: values.get(k, d)
    rec = tmp_path / "recordings" / "pending"
    rec.mkdir(parents=True, exist_ok=True)
    m.facade.get_recording_folder.return_value = str(rec)
    m.facade.get_current_session_name.return_value = session
    m.facade.stage_file_for_export.side_effect = lambda f: None
    m.recording = MagicMock()
    m.recording.recording_intended_start_at = start_at
    m.recording.recording_start_time = start_at or time.time()
    # The session's protocol, as start_recording delivers it; no
    # protocol_start_at unless a test sets one (the older-controller path).
    m.recording.session_protocol = protocol
    m.recording.session_protocol_start_at = None
    csv_path = rec / "sessA_ttl_test_(0_20261116-120000).csv"
    m._open_ttl_file(str(csv_path))
    m.is_recording = True
    return m, pin_objs, csv_path


def _rows(csv_path):
    lines = csv_path.read_text().splitlines()[1:]
    return [line.split(",") for line in lines]


def _proto(*steps, **top):
    return {"version": 1, "steps": list(steps), **top}


class TestScheduledPinRefusals:
    def test_pulse_pin_refused_while_recording(self):
        m = _make_ttl(pin_configs={17: {"mode": "scheduled"}},
                      output_pins=[_output_pin(17)], scheduled_pins=[17],
                      is_recording=True)
        result = m.pulse_pin(17)
        assert result["result"] == "error"
        assert "scheduled" in result["message"]

    def test_test_pin_refused_while_recording(self):
        m = _make_ttl(pin_configs={17: {"mode": "scheduled"}},
                      output_pins=[_output_pin(17)], scheduled_pins=[17],
                      is_recording=True)
        assert m.test_pin(17, duration=0.1)["result"] == "error"

    def test_bench_pulse_allowed_outside_a_recording(self):
        m = _make_ttl(pin_configs={17: {"mode": "scheduled"}},
                      output_pins=[_output_pin(17)], scheduled_pins=[17])
        m.config.get.side_effect = lambda k, d=None: d
        with patch("src.modules.variants.ttl.ttl_module.time.sleep"):
            assert m.pulse_pin(17, duration_ms=1)["result"] == "success"


class TestAssignScheduledPin:
    def test_scheduled_pin_is_an_inactive_output(self):
        m = _make_ttl()
        m.config.get.side_effect = _cfg({"17": {"mode": "scheduled"}})
        with patch("src.modules.variants.ttl.ttl_module.gpiozero.LED") as led, \
                patch("src.modules.variants.ttl.ttl_module.time.sleep"):
            m.assign_pins()
        led.assert_called_once_with(17)
        assert m.scheduled_pins == [17]
        assert len(m.output_pins) == 1
        led.return_value.on.assert_called_once()  # active_low: inactive = on()


class TestProtocolStart:
    def test_invalid_protocol_refuses_the_recording(self, tmp_path):
        m, _, _ = _protocol_ttl(tmp_path, _proto(
            {"at_s": 0, "action": "pulse", "params": {"pin": 5, "width_s": 0.1}}))
        m.is_recording = False
        m._get_ttl_filename = MagicMock(return_value=str(tmp_path / "x.csv"))
        m._start_pin_generators = MagicMock()
        assert m._start_new_recording() is False
        m._start_pin_generators.assert_not_called()
        status = m.facade.send_status.call_args[0][0]
        assert status["type"] == "recording_start_failed"
        assert "pin 5" in status["error"]

    def test_validate_protocol_command(self, tmp_path):
        m, _, _ = _protocol_ttl(tmp_path, _proto(
            {"at_s": 1, "action": "pulse", "params": {"pin": 17, "width_s": 0.5}}))
        r = m.validate_protocol()
        assert r["result"] == "success"
        assert r["edges"] == 2 and r["duration_s"] == 1.5 and r["pins"] == [17]
        bad = m.validate_protocol({"version": 1, "steps": [{"action": "x"}]})
        assert bad["result"] == "error" and bad["errors"]


class TestProtocolRunner:
    def _run(self, m, csv_path, timeout=3.0):
        m._start_protocol(m._expand_protocol(), str(csv_path))
        m._protocol_thread.join(timeout)
        assert not m._protocol_thread.is_alive()

    def test_fires_every_edge_on_time_and_logs_it(self, tmp_path):
        t0 = time.time() + 0.05
        m, pins, csv_path = _protocol_ttl(tmp_path, _proto(
            {"at_s": 0, "action": "set", "params": {"pin": 17, "level": "high"}},
            {"at_s": 0.1, "action": "set", "params": {"pin": 17, "level": "low"}},
            {"at_s": 0.15, "action": "train",
             "params": {"pin": 22, "rate_hz": 20, "width_s": 0.01, "count": 3}},
        ), start_at=t0)
        self._run(m, csv_path)
        rows = _rows(csv_path)
        assert [(r[1], r[3]) for r in rows] == [
            ("17", "TTLValue.HIGH"), ("17", "TTLValue.LOW"),
            ("22", "TTLValue.HIGH"), ("22", "TTLValue.LOW"),
            ("22", "TTLValue.HIGH"), ("22", "TTLValue.LOW"),
            ("22", "TTLValue.HIGH"), ("22", "TTLValue.LOW"),
        ]
        planned = [0, 0.1, 0.15, 0.16, 0.2, 0.21, 0.25, 0.26]
        for row, t in zip(rows, planned):
            late = int(row[0]) / 1e9 - (t0 + t)
            assert -0.0005 < late < 0.015  # never early; loose bound for CI
            assert "protocol step=" in row[4] and "late_ms=" in row[4]
        st = m.protocol_status()
        assert st["finished"] and not st["running"]
        assert st["fired"] == 8 and st["missed"] == 0
        assert pins[0].on.call_count == 1 and pins[1].on.call_count == 3

        record = json.loads(
            (tmp_path / "recordings" / "pending" /
             "sessA_ttl_test_(0_20261116-120000)_protocol.json").read_text())
        assert record["session_start_at"] == t0
        assert len(record["edges"]) == 8 and record["resumed"] is False
        m.facade.stage_file_for_export.assert_called()

    def test_stop_mid_protocol_drives_held_pins_low(self, tmp_path):
        m, pins, csv_path = _protocol_ttl(tmp_path, _proto(
            {"at_s": 0, "action": "set", "params": {"pin": 17, "level": "high"}},
            {"at_s": 30, "action": "set", "params": {"pin": 17, "level": "low"}},
        ), start_at=time.time())
        m._start_protocol(m._expand_protocol(), str(csv_path))
        time.sleep(0.1)
        started = time.monotonic()
        m._stop_protocol()
        assert time.monotonic() - started < 1.0  # stop doesn't wait out the sleep
        rows = _rows(csv_path)
        assert [(r[1], r[3]) for r in rows] == [
            ("17", "TTLValue.HIGH"), ("17", "TTLValue.LOW")]
        assert "protocol stopped" in rows[-1][4]
        pins[0].off.assert_called()  # active_high: inactive = off()

    def test_hold_end_state_leaves_pin_high_at_natural_end(self, tmp_path):
        m, _, csv_path = _protocol_ttl(tmp_path, _proto(
            {"at_s": 0, "action": "set", "params": {"pin": 17, "level": "high"}},
            end_state="hold"), start_at=time.time())
        self._run(m, csv_path)
        assert [r[3] for r in _rows(csv_path)] == ["TTLValue.HIGH"]

    def test_all_inactive_end_state_drops_pin_at_natural_end(self, tmp_path):
        m, _, csv_path = _protocol_ttl(tmp_path, _proto(
            {"at_s": 0, "action": "set", "params": {"pin": 17, "level": "high"}}),
            start_at=time.time())
        self._run(m, csv_path)
        rows = _rows(csv_path)
        assert [r[3] for r in rows] == ["TTLValue.HIGH", "TTLValue.LOW"]
        assert "protocol end" in rows[-1][4]

    def test_rearm_resumes_on_the_session_clock(self, tmp_path):
        """First start writes t0; a re-arm without start_at in the same session
        skips past edges (counted as missed) and restores held levels."""
        proto = _proto(
            {"at_s": 0, "action": "set", "params": {"pin": 17, "level": "high"}},
            {"at_s": 0.05, "action": "pulse", "params": {"pin": 22, "width_s": 0.01}},
            {"at_s": 0.6, "action": "pulse", "params": {"pin": 22, "width_s": 0.01}},
            {"at_s": 0.8, "action": "set", "params": {"pin": 17, "level": "low"}},
        )
        t0 = time.time() - 0.4  # session began 0.4 s ago
        first, _, _ = _protocol_ttl(tmp_path, proto, start_at=t0)
        # what the first start persisted
        first._resolve_protocol_start(TTLModule._protocol_hash(proto))

        m, pins, csv_path = _protocol_ttl(tmp_path, proto, start_at=None)
        m._start_protocol(m._expand_protocol(), str(csv_path))
        m._protocol_thread.join(3)
        st = m.protocol_status()
        assert st["resumed"], st
        rows = _rows(csv_path)
        assert rows[0][1] == "17" and "protocol resume" in rows[0][4]
        assert st["missed"] == 3  # set high + first pulse's two edges
        assert st["session_start_at"] == pytest.approx(t0)
        late = int(rows[1][0]) / 1e9 - (t0 + 0.6)
        assert -0.0005 < late < 0.015

    def test_new_session_does_not_resume(self, tmp_path):
        proto = _proto(
            {"at_s": 0, "action": "pulse", "params": {"pin": 22, "width_s": 0.01}})
        old, _, _ = _protocol_ttl(tmp_path, proto, start_at=time.time() - 100,
                                  session="old")
        old._resolve_protocol_start(TTLModule._protocol_hash(proto))
        m, _, csv_path = _protocol_ttl(tmp_path, proto, start_at=None, session="new")
        m._start_protocol(m._expand_protocol(), str(csv_path))
        m._protocol_thread.join(3)
        st = m.protocol_status()
        assert not st["resumed"] and st["fired"] == 2

    def test_runner_crash_fails_liveness(self, tmp_path):
        m, _, csv_path = _protocol_ttl(tmp_path, _proto(
            {"at_s": 0, "action": "pulse", "params": {"pin": 17, "width_s": 0.01}}),
            start_at=time.time())
        m._set_output_active = MagicMock(side_effect=RuntimeError("gpio gone"))
        self._run(m, csv_path)
        ok, reason = m._check_recording_alive()
        assert not ok and "gpio gone" in reason


class TestProtocolTest:
    """test_protocol: a bench run of the routine without recording."""

    def _bench(self, tmp_path, protocol):
        m, pins, csv_path = _protocol_ttl(tmp_path, protocol)
        m.is_recording = False
        m._pin_test_stop_flags = {}
        return m, pins, csv_path

    def _statuses(self, m):
        return [c.args[0] for c in m.facade.send_status.call_args_list
                if c.args and c.args[0].get("type") == "ttl_protocol_test"]

    def test_runs_the_protocol_without_logging_and_reports(self, tmp_path):
        m, pins, csv_path = self._bench(tmp_path, _proto(
            {"at_s": 0, "action": "pulse", "params": {"pin": 17, "width_s": 0.02}},
            {"at_s": 0.05, "action": "set", "params": {"pin": 22, "level": "high"}},
        ))
        r = m.test_protocol()
        assert r["result"] == "success" and r["edges"] == 3
        m._protocol_thread.join(3)
        assert pins[0].on.call_count == 1 and pins[0].off.call_count >= 1
        # held pin 22 goes inactive at the end of a test
        assert pins[1].on.call_count == 1 and pins[1].off.call_count >= 1
        assert _rows(csv_path) == []          # nothing in the CSV
        states = [s["state"] for s in self._statuses(m)]
        assert states == ["running", "finished"]
        assert self._statuses(m)[-1]["fired"] == 3
        assert m._protocol_error is None

    def test_starts_at_the_controllers_start_at(self, tmp_path):
        m, _, _ = self._bench(tmp_path, _proto(
            {"at_s": 0, "action": "pulse", "params": {"pin": 17, "width_s": 0.01}}))
        start_at = time.time() + 0.3
        r = m.test_protocol(start_at=start_at)
        assert r["started_at"] == start_at
        m._protocol_thread.join(3)
        m2, _, _ = self._bench(tmp_path, _proto(
            {"at_s": 0, "action": "pulse", "params": {"pin": 17, "width_s": 0.01}}))
        r2 = m2.test_protocol(start_at=time.time() - 60)   # stale: starts now
        assert r2["started_at"] > time.time() - 1
        m2._protocol_thread.join(3)

    def test_uses_a_passed_protocol_over_the_saved_one(self, tmp_path):
        m, pins, _ = self._bench(tmp_path, _proto(
            {"at_s": 0, "action": "pulse", "params": {"pin": 17, "width_s": 0.01}}))
        r = m.test_protocol(_proto(
            {"at_s": 0, "action": "pulse", "params": {"pin": 22, "width_s": 0.01}}))
        m._protocol_thread.join(3)
        assert r["pins"] == [22]
        assert pins[0].on.call_count == 0 and pins[1].on.call_count == 1

    def test_stop_ends_it_and_sets_pins_inactive(self, tmp_path):
        m, pins, _ = self._bench(tmp_path, _proto(
            {"at_s": 0, "action": "set", "params": {"pin": 17, "level": "high"}},
            {"at_s": 30, "action": "set", "params": {"pin": 17, "level": "low"}}))
        m.test_protocol()
        deadline = time.time() + 2
        while pins[0].on.call_count == 0 and time.time() < deadline:
            time.sleep(0.01)
        assert m._protocol_test_running()
        assert m.test_pin(17)["result"] == "error"   # pin busy with the test
        m.stop_protocol_test()
        assert not m._protocol_test_running()
        assert pins[0].off.call_count >= 1
        assert [s["state"] for s in self._statuses(m)][-1] == "stopped"

    def test_refused_while_recording(self, tmp_path):
        m, _, _ = _protocol_ttl(tmp_path, _proto(
            {"at_s": 0, "action": "pulse", "params": {"pin": 17, "width_s": 0.01}}))
        r = m.test_protocol()
        assert r["result"] == "error" and "recording" in r["message"]
        assert self._statuses(m)[-1]["state"] == "refused"

    def test_refused_when_invalid_naming_the_reason(self, tmp_path):
        m, _, _ = self._bench(tmp_path, _proto(
            {"at_s": 0, "action": "pulse", "params": {"pin": 5, "width_s": 0.01}}))
        r = m.test_protocol()
        assert r["result"] == "error" and "not a 'scheduled' output pin" in r["message"]

    def test_runner_failure_in_a_test_is_not_a_recording_failure(self, tmp_path):
        m, pins, _ = self._bench(tmp_path, _proto(
            {"at_s": 0, "action": "pulse", "params": {"pin": 17, "width_s": 0.01}}))
        m._set_output_active = MagicMock(side_effect=RuntimeError("gpio gone"))
        m.test_protocol()
        m._protocol_thread.join(3)
        assert m._protocol_error is None
        last = self._statuses(m)[-1]
        assert last["state"] == "error" and "gpio gone" in last["message"]


class TestSessionProtocol:
    """Protocols come with the session (start_recording), not the config."""

    def test_settings_protocol_is_not_run(self, tmp_path):
        m, _, _ = _protocol_ttl(tmp_path, None)
        old = _proto({"at_s": 0, "action": "pulse", "params": {"pin": 17, "width_s": 0.01}})
        values = {"ttl.protocol": old, "ttl.active_logic": "active_high"}
        m.config.get.side_effect = lambda k, d=None: values.get(k, d)
        assert m._expand_protocol() is None

    def test_controller_t0_wins_and_first_start_is_not_a_resume(self, tmp_path):
        t0 = time.time() + 0.05
        m, _, _ = _protocol_ttl(tmp_path, _proto(
            {"at_s": 0, "action": "pulse", "params": {"pin": 17, "width_s": 0.01}}), start_at=t0)
        m.recording.session_protocol_start_at = t0
        got, resumed = m._resolve_protocol_start("h")
        assert got == t0 and resumed is False

    def test_rearm_with_controller_t0_resumes_on_the_session_clock(self, tmp_path):
        t0 = time.time() - 30
        m, _, _ = _protocol_ttl(tmp_path, _proto(
            {"at_s": 0, "action": "pulse", "params": {"pin": 17, "width_s": 0.01}}), start_at=None)
        m.recording.session_protocol_start_at = t0
        got, resumed = m._resolve_protocol_start("h")
        assert got == t0 and resumed is True


class TestExperimentMarker:
    """experiment_marker: active from recording start until it stops, both
    edges in the events file."""

    def _module(self):
        pin = MagicMock()
        pin.pin.number = 6
        m = _make_ttl(output_pins=[pin], experiment_marker_pins=[6],
                      pin_configs={6: {"mode": "experiment_marker"}})
        m._set_output_active = MagicMock()
        m._set_output_inactive = MagicMock()
        m._write_ttl_event = MagicMock()
        return m, pin

    def test_active_at_start_inactive_at_stop(self):
        m, pin = self._module()
        m._start_experiment_markers()
        m._set_output_active.assert_called_once_with(pin)
        assert m._write_ttl_event.call_args[0][1:] == (6, TTLValue.HIGH)
        m._end_experiment_markers()
        m._set_output_inactive.assert_called_once_with(pin)
        assert m._write_ttl_event.call_args[0][1:] == (6, TTLValue.LOW)

    def test_stop_without_start_logs_nothing(self):
        m, _pin = self._module()
        m._end_experiment_markers()
        m._write_ttl_event.assert_not_called()

    def test_assigned_as_an_output(self):
        m = _make_ttl()
        m.config.get.side_effect = _cfg({"6": {"mode": "experiment_marker"}})
        m._cleanup_gpio = MagicMock()
        with patch("src.modules.variants.ttl.ttl_module.gpiozero") as gz:
            gz.LED.return_value = MagicMock()
            m.assign_pins()
        assert m.experiment_marker_pins == [6]
        assert len(m.output_pins) == 1


def test_preview_names_pins_by_use():
    from src.modules.variants.ttl.ttl_module import _use_name
    assert _use_name({"mode": "scheduled"}) == "Protocol output"
    assert _use_name({"mode": "pseudorandom"}) == "Sync line"
    assert _use_name({"mode": "experiment_marker"}) == "Experiment marker"
    assert _use_name({"mode": "warp"}) == "warp"


class TestHoldPin:
    """Plain line test: on at the active level whatever the mode, then off."""

    def _m(self, **kw):
        m = _make_ttl(pin_configs={17: {"mode": "pseudorandom"}},
                      output_pins=[_output_pin(17)], **kw)
        m.config.get.side_effect = lambda k, d=None: "active_high" if k == "ttl.active_logic" else d
        return m

    def test_on_then_released(self):
        import time as _t
        m = self._m()
        pin = m.output_pins[0]
        assert m.hold_pin(17, on=True, max_s=5)["result"] == "success"
        for _ in range(100):
            if pin.on.called:
                break
            _t.sleep(0.01)
        pin.on.assert_called()
        assert m.hold_pin(17, on=False)["result"] == "success"
        for _ in range(100):
            if 17 not in m._pin_test_stop_flags:
                break
            _t.sleep(0.01)
        assert 17 not in m._pin_test_stop_flags
        pin.off.assert_called()

    def test_releases_itself(self):
        import time as _t
        m = self._m()
        m.hold_pin(17, on=True, max_s=0.1)
        _t.sleep(0.4)
        assert 17 not in m._pin_test_stop_flags
        m.output_pins[0].off.assert_called()

    def test_refused_while_recording(self):
        m = self._m(is_recording=True)
        assert m.hold_pin(17)["result"] == "error"

    def test_input_pin_refused(self):
        m = self._m()
        assert m.hold_pin(4)["result"] == "error"


# ── Monitor drawn at a card's size (/video_feed/fit) ─────────────────────

def _monitor_module():
    import collections
    m = _make_ttl()
    m.config.get.side_effect = lambda k, d=None: {"ttl.active_logic": "active_high"}.get(k, d)
    m.pin_configs = {17: {"label": "Sync"}, 27: {"label": "Shock"}}
    m.pin_state_buffers = {p: collections.deque([i % 2 == 0 for i in range(40)], maxlen=500)
                           for p in (17, 27)}
    m.led_state_buffers = {}
    m.led_strips = {}
    return m


def _size(jpeg):
    import cv2
    import numpy as np
    img = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR)
    return img.shape[1], img.shape[0]


def test_monitor_fit_key_draws_at_the_requested_size():
    m = _monitor_module()
    assert _size(m._render_monitor_key("fit", {"w": "500", "h": "300"})) == (500, 300)
    assert _size(m._render_monitor_key("fit", {"w": "1600", "h": "900"})) == (1600, 900)
    # Out-of-range values are clamped; other keys aren't served.
    assert _size(m._render_monitor_key("fit", {"w": "50", "h": "99999"})) == (200, 1400)
    assert m._render_monitor_key("other", {}) is None


def test_monitor_plain_frame_keeps_its_natural_size():
    m = _monitor_module()
    w, h = _size(m._render_monitor_frame())
    assert w == 800 and 120 <= h < 300
