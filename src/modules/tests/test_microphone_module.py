"""
Tests for src/modules/variants/microphone/microphone_module.py.

Constructs via __new__ (AudiomothModule.__init__ builds the full Module
stack and scans for AudioMoths) and fakes the soundcard recorder + the
soundfile writer, so the real recording threads run against in-memory
stand-ins.
"""

import itertools
import sys
import threading
import time
from unittest.mock import MagicMock, patch

import numpy as np

try:  # soundcard talks to PulseAudio at import time; CI has no audio server
    import soundcard  # noqa: F401
except Exception:  # pragma: no cover - depends on the host
    sys.modules["soundcard"] = MagicMock()

from src.modules.variants.microphone import microphone_module as mm  # noqa: E402

SERIALS = ("AAAA", "BBBB")


class _FakeRecorder:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def record(self, numframes):
        time.sleep(0.005)
        return np.zeros((numframes, 1), dtype=np.float32)


class _FakeSoundFile:
    """Counts blocks written per filename; tracks which files are open."""

    writes: dict = {}
    open_files: set = set()
    lock = threading.Lock()

    def __init__(self, filename, **_kw):
        self.filename = filename

    def __enter__(self):
        with self.lock:
            self.open_files.add(self.filename)
        return self

    def __exit__(self, *exc):
        with self.lock:
            self.open_files.discard(self.filename)
        return False

    def write(self, _data):
        with self.lock:
            self.writes[self.filename] = self.writes.get(self.filename, 0) + 1


def _make(tmp_path):
    m = mm.AudiomothModule.__new__(mm.AudiomothModule)
    m.logger = MagicMock()
    m.config = MagicMock()
    m.config.get.side_effect = lambda key, default=None: (
        0 if key == "recording.mic_throughput_log_secs" else default)
    m.facade = MagicMock()
    m.audiomoths = {s: f"mic-{s}" for s in SERIALS}
    m.audiomoth_inputs, m._inputs_for = {}, frozenset(SERIALS)
    m._inputs_checked_at = mm.time.monotonic()
    m.audiomoth_threads = []
    m.current_recording_files = {}
    m._segment_stop_event = threading.Event()
    m._recording_stop_event = threading.Event()
    m.is_recording = False
    m._session_clipped_samples = 0
    m._session_total_samples = 0
    m._sync_pulser = None
    m._sync_lock = threading.Lock()
    m._sync_pulses_csv = None
    m.last_sync_selftest = None
    m._find_audiomoths = lambda: None
    m._label_for = lambda serial: f"audiomoth_{serial}"
    segment = {"n": 0}

    def filename(serial):
        return str(tmp_path / f"seg{segment['n']}_{serial}.flac")

    m._get_audio_filename = filename
    return m, segment


@patch.object(mm, "soundfile")
@patch.object(mm, "soundcard")
def test_rotation_stops_the_previous_segments_threads(soundcard, soundfile,
                                                      tmp_path):
    """Desk run 2026-10-01: rotation never signalled the outgoing threads,
    so each one kept writing to its (exported, deleted) file until the
    session ended and the mic's disk filled after ~70 min."""
    _FakeSoundFile.writes, _FakeSoundFile.open_files = {}, set()
    soundfile.SoundFile = _FakeSoundFile
    soundcard.get_microphone.return_value.recorder.return_value = _FakeRecorder()
    m, segment = _make(tmp_path)

    assert m._start_new_recording()
    first_threads = list(m.audiomoth_threads)
    first_files = set(m.current_recording_files.values())
    time.sleep(0.1)

    segment["n"] = 1
    m._start_next_recording_segment()
    try:
        assert not any(t.is_alive() for t in first_threads)
        assert not (first_files & _FakeSoundFile.open_files)
        frozen = {f: _FakeSoundFile.writes.get(f, 0) for f in first_files}
        time.sleep(0.1)
        assert {f: _FakeSoundFile.writes.get(f, 0) for f in first_files} == frozen
        # ...and the new segment is recording.
        assert all(t.is_alive() for t in m.audiomoth_threads)
        assert len(m.audiomoth_threads) == len(SERIALS)
    finally:
        m._stop_recording()
    assert not any(t.is_alive() for t in m.audiomoth_threads + first_threads)
    m.logger.error.assert_not_called()


@patch.object(mm, "soundfile")
@patch.object(mm, "soundcard")
def test_new_session_gets_fresh_stop_events(soundcard, soundfile, tmp_path):
    """Convention (supervised threads): never clear() a used Event; a thread
    still holding the old one must not be revived by the next start."""
    soundfile.SoundFile = _FakeSoundFile
    soundcard.get_microphone.return_value.recorder.return_value = _FakeRecorder()
    m, _segment = _make(tmp_path)
    old_seg, old_rec = m._segment_stop_event, m._recording_stop_event
    old_rec.set()

    assert m._start_new_recording()
    try:
        assert m._segment_stop_event is not old_seg
        assert m._recording_stop_event is not old_rec
        assert old_rec.is_set()
    finally:
        m._stop_recording()


# ---------------------------------------------------------------------------
# A/V sync test rig: sync_selftest / sync_pulses (docs/AV_SYNC_TEST.md)
# ---------------------------------------------------------------------------

SYNC_RATE = 48_000
SYNC_LATENCY_S = 0.030   # the fake audio path places each buzz 30 ms late


class _ClockedRecorder:
    """Real-time fake AudioMoth stream: sample k is captured at t0 + k/rate
    (t0 = stream open, which is where the module stamps STARTED), and a
    3 kHz burst lands SYNC_LATENCY_S after every pulse the fake pulser
    fires."""

    def __init__(self, edges):
        self.edges = edges

    def __enter__(self):
        self.t0 = time.time()
        self.n = 0
        self.rng = np.random.default_rng(0)
        return self

    def __exit__(self, *exc):
        return False

    def record(self, numframes):
        target = self.t0 + (self.n + numframes) / SYNC_RATE
        delay = target - time.time()
        if delay > 0:
            time.sleep(delay)
        x = self.rng.normal(0, 0.002, numframes)
        k = np.arange(int(0.05 * SYNC_RATE))
        burst = 0.5 * np.sin(2 * np.pi * 3000 * k / SYNC_RATE)
        for e in list(self.edges):
            at = round((e / 1e9 + SYNC_LATENCY_S - self.t0) * SYNC_RATE) - self.n
            lo, hi = max(0, at), min(numframes, at + burst.size)
            if lo < hi:
                x[lo:hi] += burst[lo - at:hi - at]
        self.n += numframes
        return x[:, None].astype(np.float32)


class _FakePulser:
    instances: list = []
    all_edges: list = []     # read by _ClockedRecorder as edges happen

    def __init__(self, buzzer_pin, led_pin, drive="dc", tone_hz=4000.0):
        self.buzzer_pin, self.led_pin = buzzer_pin, led_pin
        self.drive, self.tone_hz = drive, tone_hz
        self.edges: list = []
        _FakePulser.instances.append(self)

    def pulse(self, duration_ms):
        from src.modules.sync_pulser import PulseEdge
        t = time.time_ns()
        self.edges.append(t)
        _FakePulser.all_edges.append(t)
        time.sleep(duration_ms / 1000)
        return PulseEdge(on_ns=t, on_spread_ns=2000, off_ns=time.time_ns())

    def close(self):
        pass


def _sync_module(tmp_path, buzzer_pin=17):
    m, _ = _make(tmp_path)
    cfg = {
        "recording.mic_throughput_log_secs": 0,
        "audiomoth.sample_rate": SYNC_RATE,
        "microphone.frame_num": 4800,
        "microphone.block_size": 4800,
        "sync_pulse.buzzer_pin": buzzer_pin,
        "sync_pulse.led_pin": 27,
    }
    m.config.get.side_effect = lambda key, default=None: cfg.get(key, default)
    m.audiomoths = {"AAAA": "mic-AAAA"}
    return m


def _sf_probe(path):
    import soundfile
    info = soundfile.info(path)
    return int(info.frames), int(info.samplerate)


def test_sync_selftest_measures_buzz_to_audio_delay(tmp_path):
    """End to end through the real recorder thread, FLAC writer, sidecar,
    audio_align.parse_mic_sidecar anchor and onset detector: a buzz the
    fake stream delays by 30 ms must come back as ~+30 ms."""
    from src.controller import audio_align

    _FakePulser.instances, _FakePulser.all_edges = [], []
    m = _sync_module(tmp_path)
    with patch.object(mm, "SyncPulser", _FakePulser), \
         patch.object(audio_align, "_probe_audio", _sf_probe), \
         patch.object(mm, "soundcard") as soundcard:
        soundcard.get_microphone.return_value.recorder.side_effect = (
            lambda **_kw: _ClockedRecorder(_FakePulser.all_edges))
        ack = m.sync_selftest(pulses=3, interval_s=1.0, pulse_ms=20, lead_s=2.0)
        assert ack["result"] == "started"
        deadline = time.time() + 40
        while not m.facade.send_status.called and time.time() < deadline:
            time.sleep(0.05)

    status = m.facade.send_status.call_args[0][0]
    assert status["type"] == "sync_selftest_result"
    assert status["status"] == "ok", status
    r = status["microphones"]["audiomoth_AAAA"]
    assert r["detected"] == 3
    # +up to one GIL switch interval (5 ms): STARTED is stamped in Python
    # after the stream opens, and another thread can hold the GIL between
    # the two -- a real (small) jitter source on the device too.
    assert SYNC_LATENCY_S * 1e3 - 1 <= r["mean_ms"] <= SYNC_LATENCY_S * 1e3 + 7
    assert r["std_ms"] < 1.0
    assert m.last_sync_selftest is not None
    m.facade.add_session_file.assert_not_called()   # scratch, never exported


class _LatencyClockedRecorder(_ClockedRecorder):
    """Also reports a stream latency, as PipeWire does: how long ago the
    next unread sample was captured, plus a fixed per-device bias (what
    the self-test calibrates out)."""

    BIAS_S = -0.006

    @property
    def latency(self):
        return time.time() - (self.t0 + self.n / SYNC_RATE) + self.BIAS_S


def _run_selftest(m, recorder_cls, **kwargs):
    from src.controller import audio_align

    _FakePulser.instances, _FakePulser.all_edges = [], []
    m.facade.send_status.reset_mock()
    with patch.object(mm, "SyncPulser", _FakePulser), \
         patch.object(audio_align, "_probe_audio", _sf_probe), \
         patch.object(mm, "soundcard") as soundcard:
        soundcard.get_microphone.return_value.recorder.side_effect = (
            lambda **_kw: recorder_cls(_FakePulser.all_edges))
        assert m.sync_selftest(pulses=3, interval_s=1.0, pulse_ms=20,
                               lead_s=2.0, **kwargs)["result"] == "started"
        deadline = time.time() + 40
        while time.time() < deadline:
            sent = [c[0][0] for c in m.facade.send_status.call_args_list]
            done = [s for s in sent if s["type"] == "sync_selftest_result"]
            if done:
                return done[0], sent
            time.sleep(0.05)
    raise AssertionError("no sync_selftest_result")


def test_sync_selftest_calibrates_the_latency_anchor(tmp_path):
    """With LAT lines the self-test measures the AudioMoth's anchor offset
    and stores it; the next recording carries it in its sidecar and the
    same buzz then comes back at ~0 ms."""
    m = _sync_module(tmp_path)
    cfg = {k: m.config.get(k) for k in (
        "recording.mic_throughput_log_secs", "audiomoth.sample_rate",
        "microphone.frame_num", "microphone.block_size",
        "sync_pulse.buzzer_pin", "sync_pulse.led_pin")}
    m.config.get.side_effect = lambda key, default=None: cfg.get(key, default)
    m.config.set.side_effect = lambda key, value, persist=True: cfg.__setitem__(key, value)

    status, sent = _run_selftest(m, _LatencyClockedRecorder)
    r = status["microphones"]["audiomoth_AAAA"]
    assert r["anchor"] == "latency" and not r["latency_offset_calibrated"], r
    # truth 30 ms buzz delay; the anchor sits BIAS early -> offset 30 - BIAS
    want = SYNC_LATENCY_S * 1e3 - _LatencyClockedRecorder.BIAS_S * 1e3
    entry = cfg["audiomoth_sync_offsets_ms"]["AAAA"]
    assert abs(entry["offset_ms"] - want) < 1.5, cfg
    assert entry["sample_rate"] == SYNC_RATE and entry["block_size"] == 4800
    assert abs(entry["calibrated_at"] - time.time()) < 60
    assert status["calibrated"] == {"audiomoth_AAAA": r["measured_offset_ms"]}
    assert any(s["type"] == "module_config_updated" for s in sent)

    status, _ = _run_selftest(m, _LatencyClockedRecorder)
    r = status["microphones"]["audiomoth_AAAA"]
    assert r["latency_offset_calibrated"] and abs(r["median_ms"]) < 1.5, r


def test_sync_selftest_on_the_external_mic_measures_but_does_not_calibrate(tmp_path):
    """mic_input="current" leaves a unit on its external mic; the result
    uses external_distance_m for its flight time and is never stored."""
    m = _sync_module(tmp_path)
    cfg = {k: m.config.get(k) for k in (
        "recording.mic_throughput_log_secs", "audiomoth.sample_rate",
        "microphone.frame_num", "microphone.block_size",
        "sync_pulse.buzzer_pin", "sync_pulse.led_pin")}
    m.config.get.side_effect = lambda key, default=None: cfg.get(key, default)
    m.config.set.side_effect = lambda key, value, persist=True: cfg.__setitem__(key, value)
    m.audiomoth_inputs = {"AAAA": {"external": True, "active": "external"}}
    m._refresh_inputs = lambda: m.audiomoth_inputs
    m._set_input = MagicMock(return_value=True)

    status, _ = _run_selftest(m, _LatencyClockedRecorder, mic_input="current",
                              external_distance_m=1.0)
    m._set_input.assert_not_called()
    r = status["microphones"]["audiomoth_AAAA"]
    assert status["mic_input"] == "current"
    assert r["input"] == "external" and r["mic_distance_m"] == 1.0, r
    assert r["measured_offset_ms"] is not None
    assert "external" in r["calibration_skipped"]
    assert status["calibrated"] == {} and "audiomoth_sync_offsets_ms" not in cfg


def test_sync_selftest_rejects_a_bad_mic_input(tmp_path):
    m = _sync_module(tmp_path)
    assert m.sync_selftest(mic_input="ext")["result"] == "error"
    assert m.sync_selftest(external_distance_m=-1)["result"] == "error"


def test_sync_selftest_without_lat_lines_does_not_calibrate(tmp_path):
    m = _sync_module(tmp_path)
    status, sent = _run_selftest(m, _ClockedRecorder)   # no .latency
    r = status["microphones"]["audiomoth_AAAA"]
    assert r["anchor"] == "started" and r["measured_offset_ms"] is None
    assert "LAT" in r["calibration_skipped"] and status["calibrated"] == {}
    m.config.set.assert_not_called()
    assert not any(s["type"] == "module_config_updated" for s in sent)


def test_sync_offset_reads_both_entry_formats(tmp_path):
    m = _sync_module(tmp_path)
    offsets = {"OLD": -6.4, "NEW": {"offset_ms": -3.5, "calibrated_at": 1.0},
               "BAD": {"calibrated_at": 1.0}}
    m.config.get.side_effect = lambda key, default=None: (
        offsets if key == "audiomoth_sync_offsets_ms" else default)
    assert m._sync_offset_ms("OLD") == -6.4
    assert m._sync_offset_ms("NEW") == -3.5
    assert m._sync_offset_ms("BAD") is None and m._sync_offset_ms("NONE") is None


def test_calibration_refuses_a_poor_self_test():
    from types import SimpleNamespace
    fit = SimpleNamespace(anchor="latency", latency_offset_ms=-4.8)
    good = [SimpleNamespace(offset_ms=10.0 + 0.1 * i, snr_db=33.0) for i in range(8)]
    value, why = mm.AudiomothModule._calibration(fit, good)
    assert why is None and abs(value - (-4.8 + 10.35)) < 1e-6
    assert "detected" in mm.AudiomothModule._calibration(fit, good[:2] + [None] * 6)[1]
    quiet = [SimpleNamespace(offset_ms=o.offset_ms, snr_db=18.0) for o in good]
    assert "quiet" in mm.AudiomothModule._calibration(fit, quiet)[1]
    spread = [SimpleNamespace(offset_ms=10.0 + 5 * i, snr_db=33.0) for i in range(8)]
    assert "spread" in mm.AudiomothModule._calibration(fit, spread)[1]


def test_sync_selftest_refuses_while_recording_or_unconfigured(tmp_path):
    m = _sync_module(tmp_path)
    m.is_recording = True
    assert m.sync_selftest()["result"] == "error"
    m = _sync_module(tmp_path, buzzer_pin=None)
    with patch.object(mm, "SyncPulser", _FakePulser):
        assert "buzzer_pin" in m.sync_selftest()["message"]


def test_sync_pulses_logs_edges_and_csv_is_staged_at_stop(tmp_path):
    _FakePulser.instances = []
    m = _sync_module(tmp_path)
    m.facade.get_filename_prefix.return_value = str(tmp_path / "sess_audiomoth_4703")
    m.facade.get_utc_time.return_value = "20261002-100000"
    m.facade.get_segment_id.return_value = 0
    assert m.sync_pulses()["result"] == "error"          # not recording

    m.is_recording = True
    with patch.object(mm, "SyncPulser", _FakePulser):
        ack = m.sync_pulses(count=2, interval_s=1.0, pulse_ms=10)
        assert ack["result"] == "started"
        assert m.sync_pulses()["result"] == "error"      # one train at a time
        deadline = time.time() + 10
        while m._sync_lock.locked() and time.time() < deadline:
            time.sleep(0.02)

    path = tmp_path / "sess_audiomoth_4703_sync_pulses_(0_20261002-100000).csv"
    rows = path.read_text().strip().splitlines()
    assert rows[0].startswith("edge_on_ns,")
    assert len(rows) == 3
    m.facade.add_session_file.assert_called_with(str(path))

    m.recording_start_time = time.time()
    m._stop_recording()
    staged = [c.args[0] for c in m.facade.stage_file_for_export.call_args_list]
    assert str(path) in staged


def test_sync_pulse_config_change_releases_gpio(tmp_path):
    m = _sync_module(tmp_path)
    pulser = MagicMock()
    m._sync_pulser = pulser
    m.configure_module_special({"sync_pulse.buzzer_pin"})
    pulser.close.assert_called_once()
    assert m._sync_pulser is None


def test_levels_snapshot_holds_peak_and_skips_stale(tmp_path):
    """audio_levels for the habitat dashboard: the loudest block since the
    last send (peak_acc), reset after each read; a silent thread is dropped."""
    m, _ = _make(tmp_path)
    m.monitor_data_lock = threading.Lock()
    now = time.time()
    m.monitor_data = {
        "AAAA": {"level_db": -50.0, "peak_db": -45.0, "peak_acc": -12.0,
                 "clip_pct": 0.0, "clipping": False, "timestamp": now},
        "BBBB": {"level_db": -50.0, "peak_db": -45.0, "peak_acc": -20.0,
                 "clip_pct": 0.0, "clipping": False, "timestamp": now - 10},
    }
    levels = m._levels_snapshot()
    assert [lv["serial"] for lv in levels] == ["AAAA"]
    assert levels[0]["label"] == "audiomoth_AAAA"
    assert levels[0]["peak_db"] == -12.0
    assert m.monitor_data["AAAA"]["peak_acc"] == -200.0


# ---------------------------------------------------------------------------
# Stream latency probe (LAT sidecar lines)
# ---------------------------------------------------------------------------

class _LatencyRecorder:
    def __init__(self, latency=0.104, held=0, channels=1, fail=False):
        self._pending_chunk = np.zeros(held * channels, dtype="float32")
        self.channels, self._lat, self._fail = channels, latency, fail

    @property
    def latency(self):
        if self._fail:
            raise RuntimeError("no timing info")
        return self._lat


def test_latency_line_counts_samples_soundcard_still_holds():
    line = mm.stream_latency_line(_LatencyRecorder(latency=0.1042, held=1000), 32768)
    tag, index, t0, t1, lat_us = line.split()
    assert tag == "LAT" and int(index) == 33768 and int(lat_us) == 104200
    assert float(t0) <= float(t1)


def test_latency_line_none_when_backend_fails():
    assert mm.stream_latency_line(_LatencyRecorder(fail=True), 32768) is None


def test_sync_commands_follow_the_recording_components_flag(tmp_path):
    """A real microphone module never sets its own is_recording; the
    Recording component's flag is what says a session is running (the
    2026-11-06 desk run: sync_pulses refused mid-session, nothing logged)."""
    m = _sync_module(tmp_path)
    m.is_recording = False
    m.recording = MagicMock(is_recording=True)
    assert m.sync_selftest()["result"] == "error"           # mid-session: refused
    m.facade.get_filename_prefix.return_value = str(tmp_path / "sess")
    m.facade.get_utc_time.return_value = "20261106-130348"
    m.facade.get_segment_id.return_value = 0
    with patch.object(mm, "SyncPulser", _FakePulser):
        assert m.sync_pulses(count=1, interval_s=1.0, pulse_ms=5)["result"] == "started"
        deadline = time.time() + 10
        while m._sync_lock.locked() and time.time() < deadline:
            time.sleep(0.02)
    m.recording = MagicMock(is_recording=False)
    assert m.sync_pulses()["result"] == "error"


# ---------------------------------------------------------------------------
# Monitor spectrogram palette + call bands
# ---------------------------------------------------------------------------

def _render_spectrogram(tmp_path, monitoring: dict, lines_hz=(25000, 60000)):
    """Render one spectrogram cell over 0-96 kHz with a loud horizontal
    line at each frequency in `lines_hz`; returns (cell, row_of(hz), px0)."""
    m, _ = _make(tmp_path)
    cfg = {"monitoring.freq_lo_hz": 0, "monitoring.freq_hi_hz": 96000,
           **{f"monitoring.{k}": v for k, v in monitoring.items()}}
    m.config.get.side_effect = lambda key, default=None: cfg.get(key, default)
    m.peak_hold_data = {}
    n_bins = 960                                 # 100 Hz per bin
    frame = np.full(n_bins, -80.0, dtype=np.float32)
    for hz in lines_hz:
        frame[int(hz / 100) - 3:int(hz / 100) + 3] = -5.0
    data = {"spec_buffer": [frame] * 50, "timestamp": time.time(),
            "level_db": -30.0, "peak_db": -20.0}
    cell = m._render_cell(640, 300, "AAAA", data, "spectrogram", "band", 192000)
    plot_h, py0 = 300 - 45, 30

    def row_of(hz):
        return py0 + int((96000 - hz) / 96000 * plot_h)

    return cell, row_of, 12 + 28


def test_monitor_spectrogram_uses_the_configured_palette(tmp_path):
    cell, row_of, px0 = _render_spectrogram(tmp_path, {"colormap": "grayscale"})
    b, g, r = cell[row_of(25000), px0 + 100].astype(int)
    assert b == g == r and b > 150


def test_monitor_call_bands_colour_each_band_and_grey_the_rest(tmp_path):
    from src.shared import spectrogram_palette as sp
    bands = sp.band_presets()
    cell, row_of, px0 = _render_spectrogram(
        tmp_path, {"colormap": "inferno", "call_bands": bands},
        lines_hz=(25000, 60000, 40000))
    x = px0 + 100
    b, g, r = cell[row_of(25000), x].astype(int)      # alarm line: orange
    assert r > g > b
    b, g, r = cell[row_of(60000), x].astype(int)      # appetitive line: blue
    assert b > r and b > g
    b, g, r = cell[row_of(40000), x].astype(int)      # 40 kHz line: grey
    assert b == g == r and b > 150
    # Key bar on the plot's left edge, in the band colour.
    b, g, r = cell[row_of(25000), px0 + 1].astype(int)
    assert r > b


def test_monitor_bad_call_bands_are_ignored_not_fatal(tmp_path):
    overlapping = [{"lo_hz": 18000, "hi_hz": 50000, "palette": "band_orange"},
                   {"lo_hz": 45000, "hi_hz": 96000, "palette": "band_blue"}]
    cell, row_of, px0 = _render_spectrogram(
        tmp_path, {"colormap": "grayscale", "call_bands": overlapping})
    b, g, r = cell[row_of(25000), px0 + 100].astype(int)
    assert b == g == r and b > 150


def test_monitor_palette_mode_ignores_saved_bands(tmp_path):
    from src.shared import spectrogram_palette as sp
    cell, row_of, px0 = _render_spectrogram(
        tmp_path, {"colour_mode": "palette", "colormap": "grayscale",
                   "call_bands": sp.band_presets()})
    b, g, r = cell[row_of(25000), px0 + 100].astype(int)
    assert b == g == r and b > 150                    # palette, not band blue


def test_monitor_bands_mode_without_bands_is_grey(tmp_path):
    cell, row_of, px0 = _render_spectrogram(
        tmp_path, {"colour_mode": "bands", "colormap": "inferno", "call_bands": []})
    b, g, r = cell[row_of(25000), px0 + 100].astype(int)
    assert b == g == r and b > 150


# ---------------------------------------------------------------------------
# Per-AudioMoth gain (audiomoth_settings)
# ---------------------------------------------------------------------------

def _gain_module(tmp_path, settings, gain=2):
    m, _ = _make(tmp_path)
    cfg = {"audiomoth.gain": gain, "audiomoth_settings": settings}
    m.config.get.side_effect = lambda key, default=None: cfg.get(key, default)
    return m


def test_gain_for_uses_the_override_else_the_module_gain(tmp_path):
    m = _gain_module(tmp_path, {"AAAA": {"gain": 4}, "BBBB": {}}, gain=1)
    assert m._gain_for("AAAA") == 4
    assert m._gain_for("BBBB") == 1          # entry without a gain
    assert m._gain_for("CCCC") == 1          # no entry


def test_invalid_gain_overrides_are_skipped(tmp_path):
    m = _gain_module(tmp_path, {"AAAA": {"gain": 9}, "BBBB": {"gain": "x"},
                                "CCCC": {"gain": 0}})
    assert m._gain_overrides() == {"CCCC": 0}
    assert m.logger.warning.call_count == 2


def test_update_gain_sets_each_connected_audiomoth_by_serial(tmp_path):
    m = _gain_module(tmp_path, {"AAAA": {"gain": 4}, "ZZZZ": {"gain": 0}}, gain=2)
    calls = []

    def run(args):
        calls.append(args)
        return 0, "ok"

    m._run_audiomoth = run
    result = m.update_gain()
    assert result == {"result": "Success", "gains": {"AAAA": 4, "BBBB": 2}}
    # One targeted update per connected AudioMoth (ZZZZ isn't connected),
    # never an untargeted one that would briefly set every unit alike.
    assert calls == [["update", "gain", "4", "AAAA"], ["update", "gain", "2", "BBBB"]]


def test_update_gain_with_nothing_scanned_falls_back_to_one_update(tmp_path):
    m = _gain_module(tmp_path, {}, gain=3)
    m.audiomoths = {}
    calls = []
    m._run_audiomoth = lambda args: (calls.append(args), (0, "ok"))[1]
    assert m.update_gain()["result"] == "Success"
    assert calls == [["update", "gain", "3"]]


def test_update_gain_reports_a_failed_unit(tmp_path):
    m = _gain_module(tmp_path, {"AAAA": {"gain": 4}})
    m._run_audiomoth = lambda args: (1, "[ERROR] Could not find device ID") \
        if args[-1] == "AAAA" else (0, "ok")
    result = m.update_gain()
    assert result["result"] == "Error" and "AAAA" in result["error"]
    assert result["gains"] == {"BBBB": 2}


def test_per_device_gain_change_while_streaming_is_non_disruptive(tmp_path):
    m = _gain_module(tmp_path, {"AAAA": {"gain": 3}})
    m.is_streaming = True
    m.update_gain = MagicMock()
    m.configure_audiomoth = MagicMock()
    m.configure_module_special(["audiomoth_settings"])
    m.update_gain.assert_called_once()
    m.configure_audiomoth.assert_not_called()
    m.update_gain.reset_mock()
    m.configure_module_special(["audiomoth.gain", "audiomoth_settings"])
    m.update_gain.assert_called_once()
    m.configure_module_special(["audiomoth.sample_rate", "audiomoth_settings"])
    m.configure_audiomoth.assert_called_once()


# ---------------------------------------------------------------------------
# Microphone input: chosen per unit (default external when available),
# internal for the self-test
# ---------------------------------------------------------------------------

def test_parse_inputs_reads_the_microphone_query():
    text = ("AudioMoth-USB-Microphone 1.0.2\n"
            "2474750264200FAD - (int)\n"
            "24FCBD0864934CA8 - int (ext)\n"
            "24e1440360ad1f2b - (int) ext\n")
    assert mm.AudiomothModule._parse_inputs(text) == {
        "2474750264200FAD": {"external": False, "active": "internal"},
        "24FCBD0864934CA8": {"external": True, "active": "external"},
        "24E1440360AD1F2B": {"external": True, "active": "internal"},
    }


class _FakeMoths:
    """Stands in for the AudioMoth tool: tracks each unit's active input."""

    def __init__(self, units):  # serial -> (external available, active)
        self.units = dict(units)
        self.calls = []

    def __call__(self, args):
        self.calls.append(args)
        if args == ["microphone"]:
            lines = []
            for serial, (ext, active) in self.units.items():
                i = "(int)" if active == "internal" else "int"
                e = ("(ext)" if active == "external" else "ext") if ext else ""
                lines.append(f"{serial} - {i} {e}".rstrip())
            return 0, "\n".join(lines)
        if args[0] == "microphone" and len(args) == 3:
            ext, _ = self.units[args[2]]
            self.units[args[2]] = (ext, "external" if args[1] == "ext" else "internal")
            return 0, f"Sent MICROPHONE command to device ID {args[2]}."
        return 0, "ok"


def _input_module(tmp_path, units, settings=None):
    m, _ = _make(tmp_path)
    cfg = {"audiomoth_settings": settings or {}}
    m.config.get.side_effect = lambda key, default=None: cfg.get(key, default)
    m.audiomoth_inputs, m._inputs_for = {}, frozenset()
    m.audiomoths = {s: f"mic-{s}" for s in units}
    fake = _FakeMoths(units)
    m._run_audiomoth = fake
    return m, fake


def test_units_with_an_external_mic_are_switched_to_it(tmp_path):
    m, fake = _input_module(tmp_path, {"AAAA000000000001": (True, "internal"),
                                       "BBBB000000000002": (False, "internal")})
    assert m._apply_inputs() == ["AAAA000000000001"]
    assert fake.units["AAAA000000000001"][1] == "external"
    assert fake.units["BBBB000000000002"][1] == "internal"
    assert m._input_for("AAAA000000000001") == "external"
    # Already right: no switch the second time.
    fake.calls.clear()
    assert m._apply_inputs() == []
    assert fake.calls == [["microphone"]]


def test_monitor_tag_shows_the_active_microphone(tmp_path):
    m, _ = _make(tmp_path)
    m.audiomoth_inputs = {"AAAA": {"external": True, "active": "external"},
                          "BBBB": {"external": False, "active": "internal"}}
    assert m._input_tag("AAAA") == "(ext)"
    assert m._input_tag("BBBB") == "(int)"
    assert m._input_tag("CCCC") == ""          # never answered the query


def test_a_unit_set_to_internal_stays_on_it(tmp_path):
    """input: internal keeps a unit off its external mic, and puts it back
    when the firmware switches to a newly plugged-in mic."""
    serial = "AAAA000000000001"
    m, fake = _input_module(tmp_path, {serial: (True, "external")},
                            {serial: {"input": "internal"}})
    assert m._apply_inputs() == [serial]
    assert fake.units[serial][1] == "internal"
    fake.units[serial] = (True, "external")    # mic re-plugged: firmware flips
    m._find_audiomoths = lambda: None
    m._check_audiomoths()                      # inside the recheck window
    assert fake.units[serial][1] == "external"
    m._inputs_checked_at -= mm.AudiomothModule._INPUT_RECHECK_S + 1
    m._check_audiomoths()
    assert fake.units[serial][1] == "internal"


class _LaggyMoths(_FakeMoths):
    """The first switch is dropped, like firmware 1.3.2 after an UPDATE."""

    def __init__(self, units):
        super().__init__(units)
        self.drop = 1

    def __call__(self, args):
        if args[0] == "microphone" and len(args) == 3 and self.drop:
            self.drop -= 1
            self.calls.append(args)
            return 0, "Sent MICROPHONE command"
        return super().__call__(args)


def test_a_dropped_switch_is_resent_and_confirmed(tmp_path):
    serial = "AAAA000000000001"
    m, _ = _input_module(tmp_path, {serial: (True, "internal")})
    fake = _LaggyMoths({serial: (True, "internal")})
    m._run_audiomoth = fake
    with patch.object(mm.time, "sleep"):
        assert m._set_input(serial, "external")
    assert fake.units[serial][1] == "external"
    assert [c for c in fake.calls if len(c) == 3] == [["microphone", "ext", serial]] * 2


def test_microphone_commands_wait_after_an_update(tmp_path):
    m, _ = _make(tmp_path)
    slept = []
    with patch.object(mm.subprocess, "run") as run, \
         patch.object(mm.time, "sleep", side_effect=slept.append):
        run.return_value = MagicMock(returncode=0, stdout="ok", stderr="")
        m._run_audiomoth(["update", "gain", "2", "AAAA"])
        m._run_audiomoth(["microphone"])
    assert slept and 0.5 < slept[0] <= 1.0


def test_external_chosen_but_absent_and_bad_values_leave_the_unit_alone(tmp_path):
    m, fake = _input_module(tmp_path, {"AAAA000000000001": (False, "internal"),
                                       "BBBB000000000002": (True, "external")},
                            {"AAAA000000000001": {"input": "external"},
                             "BBBB000000000002": {"input": "ext"}})
    assert m._apply_inputs() == []
    assert fake.calls == [["microphone"]]
    assert m._input_pref("BBBB000000000002") is None   # invalid -> default


def test_inputs_are_not_switched_while_recording_or_mid_selftest(tmp_path):
    serial = "AAAA000000000001"
    m, fake = _input_module(tmp_path, {serial: (True, "internal")})
    m.is_recording = True
    assert m._apply_inputs() == [] and fake.calls == []
    m.is_recording = False
    with m._sync_lock:
        assert m._apply_inputs() == [] and fake.calls == []
    assert m._apply_inputs() == [serial]


def test_an_input_change_while_streaming_is_applied_without_a_reconfigure(tmp_path):
    m, _ = _input_module(tmp_path, {})
    m.is_streaming = True
    m.update_gain, m.configure_audiomoth, m._apply_inputs = (
        MagicMock(), MagicMock(), MagicMock())
    m.configure_module_special(["audiomoth_settings"])
    m._apply_inputs.assert_called_once()
    m.configure_audiomoth.assert_not_called()


def test_selftest_runs_on_the_internal_mic_and_switches_back(tmp_path):
    m, fake = _input_module(tmp_path, {"AAAA000000000001": (True, "external"),
                                       "BBBB000000000002": (False, "internal")})
    seen = {}

    def body(*_a, **_k):
        seen.update({s: u[1] for s, u in fake.units.items()})
        raise RuntimeError("boom")             # switch-back must still happen

    m._sync_selftest_body = body
    with patch.object(mm.time, "sleep"):
        try:
            m._run_sync_selftest(MagicMock(), 3, 1.0, 50, 2.0, False)
        except RuntimeError:
            pass
    assert seen == {"AAAA000000000001": "internal", "BBBB000000000002": "internal"}
    assert fake.units["AAAA000000000001"][1] == "external"
    assert ["microphone", "ext", "BBBB000000000002"] not in fake.calls


def test_selftest_mic_input_current_leaves_the_external_mic_on(tmp_path):
    m, fake = _input_module(tmp_path, {"AAAA000000000001": (True, "external")})
    seen = {}
    m._sync_selftest_body = lambda *_a, **_k: seen.update(
        {s: u[1] for s, u in fake.units.items()}) or {}
    with patch.object(mm.time, "sleep"):
        r = m._run_sync_selftest(MagicMock(), 3, 1.0, 50, 2.0, False,
                                 mic_input="current")
    assert seen == {"AAAA000000000001": "external"} and r["mic_input"] == "current"
    assert not [c for c in fake.calls if c[1:2] in (["int"], ["ext"])]


def test_new_unit_on_the_bus_gets_its_external_mic(tmp_path):
    m, fake = _input_module(tmp_path, {"AAAA000000000001": (True, "internal")})
    m._find_audiomoths = lambda: None
    m.is_recording = False
    ok, _ = m._check_audiomoths()
    assert ok and fake.units["AAAA000000000001"][1] == "external"
    fake.calls.clear()
    m._check_audiomoths()                      # same units: no query at all
    assert fake.calls == []


# --------------------------------------------------------------------------- #
# Sample rate set at start-up (rack Pi 2026-12-16: units left at 384 kHz,
# only one per USB 2 bus got bandwidth for the live monitor)
# --------------------------------------------------------------------------- #

class _Mic:
    def __init__(self, serial, khz):
        self.name = f"{khz}kHz AudioMoth USB Microphone"
        self.id = f"alsa_input.usb-openacousticdevices.info_{khz}kHz_AudioMoth_USB_Microphone_{serial}-02.analog-stereo"


def _rate_module(tmp_path, sequence):
    """`sequence`: the mic lists successive scans return."""
    m, _ = _make(tmp_path)
    m.config.get.side_effect = lambda k, d=None: 192000 if k == "audiomoth.sample_rate" else d
    scans = iter(sequence)
    last = {"mics": []}

    def find():
        try:
            last["mics"] = next(scans)
        except StopIteration:
            pass
        m.mics = last["mics"]
        m.audiomoths = {mm.re.split(r"-|_", x.id)[-3]: x.id for x in m.mics}
    m._find_audiomoths = find
    m.configure_audiomoth = MagicMock()
    return m


def test_rate_parsed_from_the_usb_name(tmp_path):
    m = _rate_module(tmp_path, [[_Mic("AAAA", 384), _Mic("BBBB", 192)]])
    m._find_audiomoths()
    assert m._audiomoth_rates() == {"AAAA": 384000, "BBBB": 192000}


def test_units_at_another_rate_are_configured_before_streaming(tmp_path):
    m = _rate_module(tmp_path, [
        [_Mic("AAAA", 384), _Mic("BBBB", 384)],
        [_Mic("AAAA", 192)],                         # re-enumerating
        [_Mic("AAAA", 192), _Mic("BBBB", 192)],
    ])
    with patch.object(mm.time, "sleep"):
        m._match_sample_rate()
    m.configure_audiomoth.assert_called_once()
    assert m._audiomoth_rates() == {"AAAA": 192000, "BBBB": 192000}


def test_units_already_at_the_rate_are_left_alone(tmp_path):
    m = _rate_module(tmp_path, [[_Mic("AAAA", 192), _Mic("BBBB", 192)]])
    m._match_sample_rate()
    m.configure_audiomoth.assert_not_called()


# --------------------------------------------------------------------------- #
# Per-AudioMoth monitor tiles (/video_feed/<serial>), monitoring.off, dB range
# --------------------------------------------------------------------------- #

def _tile_module(tmp_path, cfg=None):
    m, _ = _make(tmp_path)
    cfg = {"audiomoth.sample_rate": 192000, **(cfg or {})}
    m.config.get.side_effect = lambda k, d=None: cfg.get(k, d)
    m.monitor_data_lock = threading.Lock()
    m.peak_hold_data = {}
    m._input_tag = lambda serial: ""
    m._monitor_palette = mm.AudiomothModule._monitor_palette.__get__(m)
    m._draw_band_key = lambda *a, **k: None
    spec = [np.full(2049, -60.0, dtype=np.float32) for _ in range(20)]
    m.monitor_data = {"AAAA": {"level_db": -40.0, "peak_db": -30.0,
                               "spec_buffer": spec,
                               "freqs": np.linspace(0, 96000, 2049),
                               "timestamp": time.time()}}
    return m


def _jpeg_size(b):
    import cv2
    img = cv2.imdecode(np.frombuffer(b, np.uint8), cv2.IMREAD_COLOR)
    return img.shape[1], img.shape[0]


def test_tile_is_the_requested_size(tmp_path):
    m = _tile_module(tmp_path)
    assert _jpeg_size(m._render_tile("AAAA", {"w": "400", "h": "150"})) == (400, 150)


def test_tile_size_is_clamped_and_bad_values_fall_back(tmp_path):
    m = _tile_module(tmp_path)
    assert _jpeg_size(m._render_tile("AAAA", {"w": "5", "h": "x"})) == (160, 200)


def test_tile_for_an_unmonitored_unit_says_so(tmp_path):
    m = _tile_module(tmp_path, {"monitoring.off": ["BBBB"]})
    assert _jpeg_size(m._render_tile("BBBB", {})) == (640, 200)


def test_monitor_off_lists_serials():
    m = mm.AudiomothModule.__new__(mm.AudiomothModule)
    m.config = MagicMock()
    m.config.get.side_effect = lambda k, d=None: {"monitoring.off": ["A", 7]}.get(k, d)
    assert m._monitor_off() == {"A", "7"}
    m.config.get.side_effect = lambda k, d=None: {"monitoring.off": "junk"}.get(k, d)
    assert m._monitor_off() == set()


def test_db_range_fixed_auto_and_too_narrow():
    m = mm.AudiomothModule.__new__(mm.AudiomothModule)
    cfg = {}
    m.config = MagicMock()
    m.config.get.side_effect = lambda k, d=None: cfg.get(k, d)
    spec = np.linspace(-90, -30, 1000)
    assert m._spectrogram_db_range(spec) == (-80.0, 0.0)
    cfg.update({"monitoring.db_floor": -70, "monitoring.db_ceiling": -65})
    assert m._spectrogram_db_range(spec) == (-70.0, -60.0)
    cfg["monitoring.db_auto"] = True
    lo, hi = m._spectrogram_db_range(spec)
    assert abs(lo - (np.percentile(spec, 10) - 3)) < 1e-6 and hi == lo + 50


def test_off_units_get_no_monitor_thread(tmp_path):
    m = _tile_module(tmp_path, {"monitoring.off": ["BBBB"],
                                "monitoring.levels_hz": 0})
    m.is_streaming = False
    m.monitor_stream = MagicMock()
    m.monitor_stream.start.return_value = True
    m.network = MagicMock()
    m.communication = None
    started = []
    m._monitor_audiomoth = lambda serial, mic_id: started.append(serial)
    assert m.start_streaming()
    for t in m.monitor_threads:
        t.join(1)
    assert started == ["AAAA"]


def test_stack_renders_the_named_units_in_order(tmp_path):
    m = _tile_module(tmp_path)
    jpeg = m._render_tile("_stack", {"serials": "AAAA,ZZZZ,AAAA", "w": "300", "h": "100"})
    assert _jpeg_size(jpeg) == (300, 300)
    assert m._render_tile("_stack", {"serials": ""}) is None
    many = ",".join(["AAAA"] * 20)
    assert _jpeg_size(m._render_tile("_stack", {"serials": many, "h": "60"}))[1] == 60 * 8


def test_stack_takes_a_height_per_unit(tmp_path):
    m = _tile_module(tmp_path)
    # hs: one height per serial; bad / missing entries fall back to h, out of
    # range ones are clamped to 60-900.
    jpeg = m._render_tile("_stack", {"serials": "AAAA,ZZZZ,AAAA", "w": "300",
                                     "h": "100", "hs": "200,x"})
    assert _jpeg_size(jpeg) == (300, 200 + 100 + 100)
    jpeg = m._render_tile("_stack", {"serials": "AAAA,ZZZZ", "w": "300", "hs": "5,5000"})
    assert _jpeg_size(jpeg) == (300, 60 + 1400)


def test_stack_takes_a_width_per_unit_padded_to_the_widest(tmp_path):
    m = _tile_module(tmp_path)
    jpeg = m._render_tile("_stack", {"serials": "AAAA,ZZZZ", "w": "300",
                                     "ws": "500,240", "hs": "100,80"})
    assert _jpeg_size(jpeg) == (500, 180)


# ---------------------------------------------------------------------------
# Live spectrogram time axis
# ---------------------------------------------------------------------------

def test_time_ticks_put_now_at_the_right_edge():
    from src.modules.variants.microphone.microphone_module import AudiomothModule as M
    ticks = M._time_ticks(3.0, 500)
    assert ticks[0] == (0.0, 500)                      # 0 s at the right edge
    assert [t for t, _ in ticks] == [0.0, 1.0, 2.0, 3.0]
    assert ticks[-1][1] == 0                           # -3 s at the left edge
    assert [M._tick_label(t) for t, _ in ticks] == ["0", "-1", "-2", "-3"]


def test_time_ticks_space_out_and_stay_inside_the_window():
    from src.modules.variants.microphone.microphone_module import AudiomothModule as M
    for span, w in [(3.0, 150), (3.0, 1200), (10.0, 900), (60.0, 200), (0.4, 300)]:
        ticks = M._time_ticks(span, w)
        xs = [x for _, x in ticks]
        assert ticks[0][0] == 0.0 and all(0 <= x <= w for x in xs)
        assert all(t <= span + 1e-9 for t, _ in ticks)
        assert len(ticks) >= 2 or span < 0.25
        gaps = [a - b for a, b in itertools.pairwise(xs)]
        assert all(g >= 40 for g in gaps)
    assert M._time_ticks(0, 500) == [] and M._time_ticks(3.0, 0) == []


def _axis_strip(cell, px0, py1, w=400):
    """The bottom few rows of the plot, where tick marks are drawn."""
    return cell[py1 - 4:py1, px0 + 2:px0 + w]


def test_spectrogram_draws_the_time_axis_on_a_normal_card(tmp_path):
    cell, _, px0 = _render_spectrogram(tmp_path, {"colormap": "grayscale"}, lines_hz=())
    py1 = 30 + (300 - 45)
    strip = _axis_strip(cell, px0, py1)
    # Tick marks are light grey on the (dark, quiet) spectrogram.
    assert (strip.max(axis=2) > 150).any()


def test_small_spectrogram_skips_the_time_axis(tmp_path):
    m, _ = _make(tmp_path)
    cfg = {"monitoring.freq_lo_hz": 0, "monitoring.freq_hi_hz": 96000,
           "monitoring.colormap": "grayscale"}
    m.config.get.side_effect = lambda key, default=None: cfg.get(key, default)
    m.peak_hold_data = {}
    frame = np.full(960, -80.0, dtype=np.float32)
    data = {"spec_buffer": [frame] * 50, "timestamp": time.time(),
            "level_db": -30.0, "peak_db": -20.0}
    cell = m._render_cell(640, 50, "AAAA", data, "spectrogram", "band", 192000, bare=True)
    py1 = 4 + (50 - 8)
    assert not (_axis_strip(cell, 40, py1).max(axis=2) > 150).any()
