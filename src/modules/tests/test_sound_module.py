"""
Tests for src/modules/variants/sound/sound_module.py.

SoundModule.__init__ probes real ALSA hardware, so tests construct via
SoundModule.__new__(SoundModule) and set only what the method under test
reads (same pattern as test_camera_base.py). Card detection itself is in
test_sound_hardware.py, the output stream in test_sound_stream.py.
"""

import json
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import numpy as np
import pytest
import soundfile

from src.modules.variants.sound.sound_module import CSV_HEADER, SoundModule

_MOD = "src.modules.variants.sound.sound_module"

DAC8X = {"present": True, "board": "HiFiBerry DAC8x", "card_id": "sndrpihifiberry",
         "card_index": 2, "device": "hw:CARD=sndrpihifiberry,DEV=0", "channels": 8,
         "outputs": 4, "presence_verified": False, "channels_from": "alsa",
         "detail": "HiFiBerry DAC8x: 8 channels, 4 stereo outputs"}
NO_CARD = {"present": False, "board": None, "card_id": None, "card_index": None,
           "device": None, "channels": 0, "outputs": 0, "presence_verified": False,
           "channels_from": None, "detail": "No sound card (other than HDMI) found"}


def _make_sound(**attrs) -> SoundModule:
    m = SoundModule.__new__(SoundModule)
    m.logger = MagicMock()
    m._sounds_dir = "/nonexistent/sounds"
    m._library_dir = "/nonexistent/library"
    m._peak_cache = {}
    m.hardware_fault = None
    m.hardware = {}
    m.sound_to_play = None
    m._stream = None
    m._stream_lock = threading.Lock()
    m._PROGRESS_FILE = "/nonexistent/sound_protocol_progress.json"
    m._protocol_status = {"running": False}
    m._protocol_error = None
    m._test_stop = None
    m._test_thread = None
    m._sound_file_handle = None
    m._sound_file_lock = threading.Lock()
    m.current_sound_event_file = None
    m.module_id = "sound_9f00"
    m.config = MagicMock()
    m.config.get.side_effect = lambda k, d=None: {
        "sound.volume": 1, "sound.duration": 1,
        "sound.output_latency_offset_ms": 0}.get(k, d)
    m.facade = MagicMock()
    for k, v in attrs.items():
        setattr(m, k, v)
    return m


class TestGetAvailableSounds:
    def test_missing_sounds_dir_returns_empty_list_not_crash(self):
        m = _make_sound()
        assert m._get_available_sounds() == []

    def test_lists_only_files(self, tmp_path):
        for n in ("a.wav", "b.wav"):
            soundfile.write(tmp_path / n, np.zeros((480, 2), np.float32), 48000)
        (tmp_path / "subdir").mkdir()
        m = _make_sound(_sounds_dir=str(tmp_path))
        assert sorted(m._get_available_sounds()) == ["a.wav", "b.wav"]


class TestHardware:
    def test_reported_in_the_sound_hardware_section(self):
        m = _make_sound()
        with patch(f"{_MOD}.sound_hardware.detect", return_value=dict(DAC8X)), \
             patch(f"{_MOD}.sound_hardware.sound_files", return_value={"t.wav": 2.0}):
            ok, msg = m._check_hifiberry()
        assert ok is True and m.hardware_fault is None and "DAC8x" in msg
        m.config.set.assert_called_once()
        section, value = m.config.set.call_args.args
        assert section == "sound_hardware"
        assert value["outputs"] == 4 and value["files"] == {"t.wav": 2.0}

    def test_absent_sets_hardware_fault_and_blocks_readiness(self):
        m = _make_sound()
        with patch(f"{_MOD}.sound_hardware.detect", return_value=dict(NO_CARD)), \
             patch(f"{_MOD}.sound_hardware.sound_files", return_value={}):
            ok, msg = m._check_hifiberry()
        assert ok is False and m.hardware_fault == msg == NO_CARD["detail"]

    def test_channel_count_kept_while_a_stream_holds_the_card(self):
        m = _make_sound(hardware={**DAC8X, "files": {}}, _stream=MagicMock())
        board_guess = {**DAC8X, "channels": 2, "outputs": 1, "channels_from": "board"}
        with patch(f"{_MOD}.sound_hardware.detect", return_value=board_guess) as det, \
             patch(f"{_MOD}.sound_hardware.sound_files", return_value={}):
            hw = m._refresh_hardware(query_channels=True)
        assert det.call_args.kwargs["run"] is None   # didn't open the device
        assert hw["outputs"] == 4 and hw["channels_from"] == "alsa"

    def test_playback_device_uses_plughw(self):
        m = _make_sound(hardware=dict(DAC8X))
        assert m._playback_device() == "plughw:CARD=sndrpihifiberry,DEV=0"


class TestPlaySound:
    def test_returns_error_when_no_sound_selected(self):
        m = _make_sound(sound_to_play=None)
        assert m._play_sound() == {
            "result": "error", "message": "no sound file available",
        }

    def test_paths_and_missing_outputs_refused(self, tmp_path):
        (tmp_path / "t.wav").write_bytes(b"x")
        m = _make_sound(_sounds_dir=str(tmp_path), hardware={**DAC8X, "outputs": 1})
        assert m._play_sound("../t.wav")["result"] == "error"
        assert m._play_sound("missing.wav")["result"] == "error"
        r = m._play_sound("t.wav", output=2)
        assert r["result"] == "error" and "output 2" in r["message"]

    def test_mixed_into_the_session_stream_when_one_is_open(self, tmp_path):
        soundfile.write(tmp_path / "t.wav", np.zeros(4800, np.float32), 48_000)
        stream = MagicMock(running=True)
        m = _make_sound(_sounds_dir=str(tmp_path), hardware=dict(DAC8X), _stream=stream)
        r = m._play_sound("t.wav", output=3, volume=0.5, duration_s=0.05)
        assert r == {"result": "success", "via": "session stream"}
        target, samples, output, meta = stream.schedule.call_args.args
        assert target is None and output == 3 and len(samples) == 2400
        assert meta["source"] == "manual"


PROTOCOL = {"version": 1, "seed": 4711, "steps": [
    {"at_s": 30, "action": "repeat", "times": 5, "every_s": 5, "jitter_s": [0, 20],
     "steps": [
         {"at_s": 0, "action": "pulse", "params": {"pins": [4, 6], "width_s": 2}},
         {"at_s": 0, "action": "play",
          "params": {"file": "tone.wav", "duration_s": 2, "output": 2}}]}]}


class FakeStream:
    instances = []

    def __init__(self, device, channels, **kw):
        self.device, self.channels, self.kw = device, channels, kw
        self.latency_s = 0.025
        self.scheduled = []
        self.running = False
        self.error = None
        FakeStream.instances.append(self)

    def start(self):
        self.running = True

    def stop(self):
        self.running = False

    def schedule(self, target, samples, output, meta=None):
        self.scheduled.append((target, len(samples), output, meta))

    def pending(self):
        return len(self.scheduled)


class TestSessionProtocol:
    def _module(self, tmp_path, protocol=PROTOCOL, t0=None):
        sounds = tmp_path / "sounds"
        sounds.mkdir()
        soundfile.write(sounds / "tone.wav", np.full(3 * 48_000, 0.1, np.float32), 48_000)
        rec = tmp_path / "rec"
        rec.mkdir()
        m = _make_sound(_sounds_dir=str(sounds))
        m.recording = SimpleNamespace(
            session_protocol=protocol,
            session_protocol_start_at=t0 if t0 is not None else time.time(),
            recording_intended_start_at=None, recording_start_time=None)
        m.facade.get_filename_prefix.return_value = str(rec / "exp1_sound_9f00")
        m.facade.get_segment_id.return_value = 0
        m.facade.get_utc_time.return_value = "20261124-120000"
        m.facade.get_current_session_name.return_value = "exp1"
        m._PROGRESS_FILE = str(tmp_path / "progress.json")
        return m

    def _detect(self, hw=DAC8X):
        return patch(f"{_MOD}.sound_hardware.detect", return_value=dict(hw))

    def test_cues_scheduled_on_the_session_clock(self, tmp_path):
        m = self._module(tmp_path, t0=time.time())
        with self._detect(), patch(f"{_MOD}.SoundStream", FakeStream):
            assert m._start_new_recording() is True
        stream = FakeStream.instances[-1]
        assert stream.device == "plughw:CARD=sndrpihifiberry,DEV=0" and stream.channels == 8
        t0 = m.recording.session_protocol_start_at
        targets = [t - t0 for t, *_ in stream.scheduled]
        assert len(targets) == 5 and targets[0] == 30
        assert all(n == 2 * 48_000 and out == 2 for _, n, out, _ in stream.scheduled)
        record_path = m.current_sound_event_file[:-4] + "_protocol.json"
        record = json.load(open(record_path))
        assert record["format"] == "saviour.sound_protocol/1"
        assert [c["t_s"] for c in record["cues"]] == pytest.approx(targets, abs=1e-5)
        assert record["output_latency_ms"] == 25.0
        m._stop_recording()
        assert stream.running is False and m._protocol_status["running"] is False

    def test_fired_sounds_logged_with_lateness(self, tmp_path):
        m = self._module(tmp_path)
        with self._detect(), patch(f"{_MOD}.SoundStream", FakeStream):
            m._start_new_recording()
        meta = FakeStream.instances[-1].scheduled[0][3]
        m._on_sound_fired(meta, meta["planned_at"] + 0.012, 0.012)
        m._close_sound_event_file()
        lines = open(m.current_sound_event_file).read().splitlines()
        assert CSV_HEADER.strip() in lines
        row = lines[-1].split(",")
        assert row[1] == "tone.wav" and row[4] == "2"
        assert row[5].startswith("protocol step=0.0.1 play late_ms=12.0")
        assert m._protocol_status["late"] == 1

    def test_rearm_skips_past_sounds(self, tmp_path):
        m = self._module(tmp_path, t0=time.time() - 300)   # all trials are past
        with self._detect(), patch(f"{_MOD}.SoundStream", FakeStream):
            assert m._start_new_recording() is True
        assert FakeStream.instances[-1].scheduled == []
        assert m._protocol_status["missed"] == 5

    def test_rearm_counts_cues_played_before_the_restart(self, tmp_path):
        t0 = time.time()
        m = self._module(tmp_path, t0=t0)
        with self._detect(), patch(f"{_MOD}.SoundStream", FakeStream):
            m._start_new_recording()
        stream = FakeStream.instances[-1]
        # The first two cues play, then the module restarts.
        for target, _, _, meta in stream.scheduled[:2]:
            m._on_sound_fired(meta, target, 0.0)
        cue_times = sorted(t - t0 for t, *_ in stream.scheduled)
        m._stop_recording()
        # Re-armed after the fourth cue's time: two played, one missed.
        (tmp_path / "rec2").mkdir()
        m2 = _make_sound(_sounds_dir=m._sounds_dir)
        m2.recording = m.recording
        m2.facade.get_filename_prefix.return_value = str(tmp_path / "rec2" / "exp1_sound")
        m2.facade.get_segment_id.return_value = 1
        m2.facade.get_utc_time.return_value = "20261124-120100"
        m2.facade.get_current_session_name.return_value = "exp1"
        m2._PROGRESS_FILE = m._PROGRESS_FILE
        with self._detect(), patch(f"{_MOD}.SoundStream", FakeStream), \
                patch(f"{_MOD}.time.time", return_value=t0 + cue_times[2] + 1.0):
            assert m2._start_new_recording() is True
        st = m2._protocol_status
        assert st["missed"] == 1 and st["played_before_resume"] == 2 and st["resumed"]
        record = json.load(open(m2.current_sound_event_file[:-4] + "_protocol.json"))
        assert (record["missed_cues"], record["played_before_resume"],
                record["skipped_on_resume"]) == (1, 2, 3)

    def test_rearm_ignores_another_sessions_progress(self, tmp_path):
        m = self._module(tmp_path, t0=time.time() - 300)
        json.dump({"session": "older", "t0": 1.0, "last_t_s": 1e9},
                  open(m._PROGRESS_FILE, "w"))
        with self._detect(), patch(f"{_MOD}.SoundStream", FakeStream):
            m._start_new_recording()
        assert m._protocol_status["missed"] == 5
        assert m._protocol_status["played_before_resume"] == 0

    def test_invalid_protocol_refuses_the_recording(self, tmp_path):
        bad = {"version": 1, "steps": [
            {"at_s": 1, "action": "play", "params": {"file": "tone.wav", "output": 5}}]}
        m = self._module(tmp_path, protocol=bad)
        with self._detect():
            assert m._start_new_recording() is False
        status = m.facade.send_status.call_args.args[0]
        assert status["reason"] == "sound_protocol" and "output 5" in status["error"]

    def test_no_card_refuses_a_protocol_with_sounds(self, tmp_path):
        m = self._module(tmp_path)
        with self._detect(NO_CARD):
            assert m._start_new_recording() is False
        assert "can't start" in m.facade.send_status.call_args.args[0]["error"]

    def test_protocol_without_sounds_needs_no_card(self, tmp_path):
        ttl_only = {"version": 1, "steps": [
            {"at_s": 1, "action": "pulse", "params": {"pin": 4, "width_s": 1}}]}
        m = self._module(tmp_path, protocol=ttl_only)
        with self._detect(NO_CARD), patch(f"{_MOD}.SoundStream", FakeStream) as fs:
            n = len(FakeStream.instances)
            assert m._start_new_recording() is True
        assert len(fs.instances) == n   # no stream opened

    def test_stream_failure_fails_liveness(self):
        m = _make_sound()
        assert m._check_recording_alive() == (True, None)
        m._on_stream_error("aplay exited (1)")
        ok, detail = m._check_recording_alive()
        assert ok is False and "aplay exited" in detail


class TestProtocolTest:
    """test_protocol: the protocol's sounds now, from the controller's
    start_at, nothing recorded."""

    SHORT = {"version": 1, "steps": [
        {"at_s": 0.1, "action": "play", "params": {"file": "tone.wav", "output": 2, "duration_s": 0.2}},
        {"at_s": 0.3, "action": "pulse", "params": {"pin": 4, "width_s": 0.1}}]}

    def _module(self, tmp_path):
        sounds = tmp_path / "sounds"
        sounds.mkdir()
        soundfile.write(sounds / "tone.wav", np.full(48_000, 0.1, np.float32), 48_000)
        m = _make_sound(_sounds_dir=str(sounds))
        m.facade.get_recording_status.return_value = False
        return m

    def _states(self, m):
        return [c.args[0]["state"] for c in m.facade.send_status.call_args_list
                if c.args[0].get("type") == "sound_protocol_test"]

    def _wait(self, m, timeout=5):
        end = time.time() + timeout
        while m._protocol_test_running() and time.time() < end:
            time.sleep(0.02)

    def test_scheduled_from_start_at_and_finishes(self, tmp_path):
        m = self._module(tmp_path)
        start_at = time.time() + 0.2
        with patch(f"{_MOD}.sound_hardware.detect", return_value=dict(DAC8X)), \
                patch(f"{_MOD}.SoundStream", FakeStream):
            res = m.test_protocol(self.SHORT, start_at=start_at)
            assert res["result"] == "success", res
            stream = FakeStream.instances[-1]
            assert [(round(t - start_at, 6), out) for t, _, out, _ in stream.scheduled] == [(0.1, 2)]
            assert stream.scheduled[0][3]["source"].startswith("protocol test")
            self._wait(m)
        assert self._states(m) == ["running", "finished"]
        assert stream.running is False and m._stream is None
        assert m._sound_file_handle is None   # nothing recorded

    def test_a_test_run_leaves_no_progress(self, tmp_path):
        m = self._module(tmp_path)
        m._PROGRESS_FILE = str(tmp_path / "progress.json")
        with patch(f"{_MOD}.sound_hardware.detect", return_value=dict(DAC8X)), \
                patch(f"{_MOD}.SoundStream", FakeStream):
            m.test_protocol(self.SHORT, start_at=time.time() + 5)
            target, _, _, meta = FakeStream.instances[-1].scheduled[0]
            m._on_sound_fired(meta, target, 0.0)
            m.stop_protocol_test()
            self._wait(m)
        assert not (tmp_path / "progress.json").exists()

    def test_stop_ends_it(self, tmp_path):
        m = self._module(tmp_path)
        long = {"version": 1, "steps": [
            {"at_s": 30, "action": "play", "params": {"file": "tone.wav"}}]}
        with patch(f"{_MOD}.sound_hardware.detect", return_value=dict(DAC8X)), \
                patch(f"{_MOD}.SoundStream", FakeStream):
            assert m.test_protocol(long)["result"] == "success"
            m.stop_protocol_test()
            self._wait(m)
        assert self._states(m)[-1] == "stopped" and m._stream is None

    def test_past_start_at_starts_now(self, tmp_path):
        m = self._module(tmp_path)
        with patch(f"{_MOD}.sound_hardware.detect", return_value=dict(DAC8X)), \
                patch(f"{_MOD}.SoundStream", FakeStream):
            res = m.test_protocol(self.SHORT, start_at=time.time() - 60)
            assert res["started_at"] > time.time()
            m.stop_protocol_test()
            self._wait(m)

    def test_refusals(self, tmp_path):
        m = self._module(tmp_path)
        ttl_only = {"version": 1, "steps": [
            {"at_s": 1, "action": "pulse", "params": {"pin": 4, "width_s": 1}}]}
        with patch(f"{_MOD}.sound_hardware.detect", return_value=dict(DAC8X)):
            assert "no sound steps" in m.test_protocol(ttl_only)["message"]
            bad = {"version": 1, "steps": [
                {"at_s": 1, "action": "play", "params": {"file": "tone.wav", "output": 9}}]}
            assert "invalid" in m.test_protocol(bad)["message"]
            m.facade.get_recording_status.return_value = True
            assert "recording" in m.test_protocol(self.SHORT)["message"]
        assert set(self._states(m)) == {"refused"}

    def test_a_recording_takes_over(self, tmp_path):
        m = self._module(tmp_path)
        long = {"version": 1, "steps": [
            {"at_s": 30, "action": "play", "params": {"file": "tone.wav"}}]}
        with patch(f"{_MOD}.sound_hardware.detect", return_value=dict(DAC8X)), \
                patch(f"{_MOD}.SoundStream", FakeStream):
            m.test_protocol(long)
            m.recording = SimpleNamespace(session_protocol=None)
            m.facade.get_filename_prefix.return_value = str(tmp_path / "exp")
            m.facade.get_segment_id.return_value = 0
            m.facade.get_utc_time.return_value = "x"
            assert m._start_new_recording() is True
            self._wait(m)
        assert not m._protocol_test_running()
        m._close_sound_event_file()


class TestBuiltSoundsStretch:
    """Built sounds (recipes from the manifest) render at the length a play
    asks for; recordings are cut from their file."""

    TONE = {"type": "tone", "freq_hz": 1000, "level_dbfs": -20, "ramp_ms": 5,
            "duration_s": 1.0, "generator_version": 2}

    def _module(self, tmp_path):
        lib = tmp_path / "lib"
        lib.mkdir()
        soundfile.write(lib / "tone.wav", np.full(48_000, 0.1, np.float32), 48_000)
        soundfile.write(lib / "bark.wav", np.full(96_000, 0.1, np.float32), 48_000)
        m = _make_sound(_library_dir=str(lib), _sounds_dir=str(tmp_path / "none"))
        m._recipes = {"tone.wav": dict(self.TONE)}
        return m

    def test_recipe_rendered_at_the_asked_length(self, tmp_path):
        m = self._module(tmp_path)
        x = m._samples("tone.wav", 1.0, 5.0)
        assert x.shape == (5 * 48_000, 2)
        rms = float(np.sqrt(np.mean(x[48_000:96_000, 0] ** 2)))
        assert 20 * np.log10(rms) == pytest.approx(-20, abs=0.2)

    def test_recording_cut_not_stretched(self, tmp_path):
        m = self._module(tmp_path)
        assert m._samples("bark.wav", 1.0, 5.0).shape[0] == 2 * 48_000
        assert m._samples("bark.wav", 1.0, 0.5).shape[0] == 24_000

    def test_no_length_plays_the_file(self, tmp_path):
        m = self._module(tmp_path)
        assert m._samples("tone.wav", 1.0, None).shape[0] == 48_000

    def test_clicks_and_too_long_refused_or_kept(self, tmp_path):
        m = self._module(tmp_path)
        m._recipes["tone.wav"] = {"type": "click", "click_us": 100, "level_dbfs": -6}
        assert m._recipe("tone.wav") is None
        m._recipes["tone.wav"] = dict(self.TONE)
        with pytest.raises(RuntimeError):
            m._samples("tone.wav", 1.0, 10_000)

    def test_sync_stores_recipes_and_hardware_lists_them(self, tmp_path):
        m = self._module(tmp_path)
        m._recipes = {}
        from src.modules.variants.sound.sound_module import _sha256
        files = [{"name": "tone.wav", "sha256": _sha256(str(tmp_path / "lib" / "tone.wav")),
                  "generator": dict(self.TONE)},
                 {"name": "bark.wav", "sha256": _sha256(str(tmp_path / "lib" / "bark.wav"))}]
        m.sync_sound_library("http://x", files)
        assert m._recipes == {"tone.wav": self.TONE}
        assert m._load_recipes() == {"tone.wav": self.TONE}
        with patch(f"{_MOD}.sound_hardware.detect", return_value=dict(DAC8X)):
            m._refresh_hardware()
        assert m.hardware["recipes"] == ["tone.wav"]
        assert "tone.wav" in m.hardware["files"] and ".recipes.json" not in m.hardware["files"]

    def test_a_new_recipe_alone_is_reported(self, tmp_path):
        m = self._module(tmp_path)
        m._recipes = {}
        from src.modules.variants.sound.sound_module import _sha256
        files = [{"name": "tone.wav", "sha256": _sha256(str(tmp_path / "lib" / "tone.wav")),
                  "generator": dict(self.TONE)}]
        with patch(f"{_MOD}.sound_hardware.detect", return_value=dict(DAC8X)):
            m._refresh_hardware()
            m.facade.send_status.reset_mock()
            m.sync_sound_library("http://x", files)   # nothing fetched, recipe new
        assert m.hardware["recipes"] == ["tone.wav"]
        sent = [c.args[0] for c in m.facade.send_status.call_args_list]
        assert any(x.get("type") == "module_config_updated" for x in sent)

    def test_protocol_step_longer_than_the_copy_is_valid(self, tmp_path):
        m = self._module(tmp_path)
        proto = {"version": 1, "steps": [
            {"at_s": 1, "action": "play", "params": {"file": "tone.wav", "duration_s": 8}}]}
        with patch(f"{_MOD}.sound_hardware.detect", return_value=dict(DAC8X)):
            exp = m._expand_protocol(proto)
        assert exp.ok, exp.errors
        assert exp.cues[0].length_s == 8

    def test_limit_counts_the_rendered_length(self, tmp_path):
        m = self._module(tmp_path)
        m.config.get.side_effect = lambda k, d=None: {
            "sound.volume": 1, "sound.max_length_s": 3}.get(k, d)
        with patch(f"{_MOD}.sound_hardware.detect", return_value=dict(DAC8X)):
            m._refresh_hardware()
        assert m._over_limit("tone.wav", 1, 5) is not None
        assert m._over_limit("tone.wav", 1, 2) is None


def _write_tone(path, amp=0.5, secs=0.5):
    soundfile.write(path, np.full(int(secs * 48_000), amp, np.float32), 48_000,
                    subtype="FLOAT")


def _limits(m, peak=0, length=0):
    m.config.get.side_effect = lambda k, d=None: {
        "sound.volume": 1, "sound.duration": 1, "sound.output_latency_offset_ms": 0,
        "sound.max_peak_dbfs": peak, "sound.max_length_s": length}.get(k, d)


class TestLibrary:
    def _module(self, tmp_path):
        (tmp_path / "sounds").mkdir()
        _write_tone(tmp_path / "sounds" / "builtin.wav")
        return _make_sound(_sounds_dir=str(tmp_path / "sounds"),
                           _library_dir=str(tmp_path / "lib"))

    def test_fetches_missing_and_removes_dropped(self, tmp_path):
        m = self._module(tmp_path)
        (tmp_path / "lib").mkdir()
        _write_tone(tmp_path / "lib" / "old.wav")
        fetched = []

        def fake_download(url, dest, digest):
            fetched.append(url)
            _write_tone(dest)

        with patch(f"{_MOD}._download", side_effect=fake_download), \
             patch(f"{_MOD}.sound_hardware.detect", return_value=dict(DAC8X)):
            r = m.sync_sound_library("http://10.0.0.1:5000",
                                     [{"name": "new.wav", "sha256": "ab"}])
        assert r == {"result": "success", "fetched": ["new.wav"], "removed": ["old.wav"],
                     "failed": {}}
        assert fetched == ["http://10.0.0.1:5000/sound_library/new.wav"]
        assert sorted(m._get_available_sounds()) == ["builtin.wav", "new.wav"]
        assert m.hardware["library_files"] == ["new.wav"]
        assert m._sound_path("builtin.wav").endswith("sounds/builtin.wav")
        status = m.facade.send_status.call_args.args[0]
        assert status["type"] == "module_config_updated"

    def test_unchanged_file_not_fetched_again(self, tmp_path):
        from src.modules.variants.sound.sound_module import _sha256
        m = self._module(tmp_path)
        (tmp_path / "lib").mkdir()
        _write_tone(tmp_path / "lib" / "same.wav")
        digest = _sha256(str(tmp_path / "lib" / "same.wav"))
        with patch(f"{_MOD}._download") as dl:
            r = m.sync_sound_library("http://c", [{"name": "same.wav", "sha256": digest}])
        dl.assert_not_called()
        assert r["fetched"] == [] and r["removed"] == []
        m.facade.send_status.assert_not_called()

    def test_failed_fetch_reported(self, tmp_path):
        m = self._module(tmp_path)
        with patch(f"{_MOD}._download", side_effect=ValueError("checksum mismatch")):
            r = m.sync_sound_library("http://c", [{"name": "x.wav", "sha256": "ab"}])
        assert r["result"] == "error" and r["failed"] == {"x.wav": "checksum mismatch"}

    def test_download_checks_the_hash(self, tmp_path):
        from src.modules.variants.sound import sound_module as sm
        src = tmp_path / "src.wav"
        src.write_bytes(b"abc")
        dest = tmp_path / "dest.wav"
        with pytest.raises(ValueError, match="checksum"):
            sm._download(src.as_uri(), str(dest), "0" * 64)
        assert not dest.exists() and not (tmp_path / "dest.wav.part").exists()
        sm._download(src.as_uri(), str(dest), sm._sha256(str(src)))
        assert dest.read_bytes() == b"abc"


class TestLimits:
    def _module(self, tmp_path, **limits):
        _write_tone(tmp_path / "loud.wav", amp=0.5, secs=2.0)    # peak -6 dBFS
        m = _make_sound(_sounds_dir=str(tmp_path))
        m.hardware = {"files": {"loud.wav": 2.0}}
        _limits(m, **limits)
        return m

    def test_off_by_default(self, tmp_path):
        assert self._module(tmp_path)._over_limit("loud.wav", 1, None) is None

    def test_peak_limit_counts_the_volume(self, tmp_path):
        m = self._module(tmp_path, peak=-12)
        assert m._file_peak_dbfs("loud.wav") == pytest.approx(-6.02, abs=0.01)
        assert "over this module's limit of -12 dBFS" in m._over_limit("loud.wav", 1, None)
        assert m._over_limit("loud.wav", 0.5, None) is None      # -12 dBFS

    def test_length_limit_uses_the_cut(self, tmp_path):
        m = self._module(tmp_path, length=1.5)
        assert "plays for 2 s" in m._over_limit("loud.wav", 1, None)
        assert m._over_limit("loud.wav", 1, 1.0) is None

    def test_play_sound_refused_over_the_limit(self, tmp_path):
        m = self._module(tmp_path, peak=-20)
        r = m._play_sound("loud.wav", output=1)
        assert r["result"] == "error" and "-20 dBFS" in r["message"]

    def test_protocol_over_the_limit_refuses_the_recording(self, tmp_path):
        m = self._module(tmp_path, length=1)
        protocol = {"version": 1, "steps": [
            {"at_s": 1, "action": "play", "params": {"file": "loud.wav"}}]}
        exp = None
        with patch(f"{_MOD}.sound_hardware.detect", return_value=dict(DAC8X)):
            exp = m._expand_protocol(protocol)
        assert not exp.ok and any("limit of 1 s" in e for e in exp.errors)
