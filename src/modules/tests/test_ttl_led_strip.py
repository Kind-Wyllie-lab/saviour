"""
LED strips on the TTL module (plans/ttl-led-strip.md): the SPI encoding in
led_strip.py, opening strips from config, and the protocol's ``leds`` steps
run on mock strips beside the pin edges.
"""

import json
import threading
import time
from unittest.mock import MagicMock, patch

import pytest

from src.modules.tests.test_ttl_module import _make_ttl, _output_pin, _proto
from src.modules.variants.ttl import led_strip as ls
from src.modules.variants.ttl import ttl_module

# ---------------------------------------------------------------------------
# led_strip.py
# ---------------------------------------------------------------------------


class TestEncode:
    def test_bit_patterns_and_framing(self):
        data = ls.encode([(0, 255, 0)], "GRB")   # G first: 0xFF, then R, B: 0x00
        body = data[1:-len(ls._TAIL)]
        assert data[0] == 0 and data[-len(ls._TAIL):] == bytes(len(ls._TAIL))
        assert body[:4] == bytes([0xCC] * 4)     # 1 bits: 1100 1100
        assert body[4:] == bytes([0x88] * 8)     # 0 bits: 1000 1000
        assert len(data) == 1 + 12 + len(ls._TAIL)

    def test_tail_is_past_the_newer_latch_time(self):
        assert len(ls._TAIL) * 8 / ls.SPI_HZ > 280e-6

    @pytest.mark.parametrize("order", ls.ORDERS)
    def test_round_trip_in_every_order(self, order):
        px = [(1, 2, 3, 4), (255, 0, 128, 9), (17, 34, 51, 255)]
        want = px if order.endswith("W") else [p[:3] for p in px]
        assert ls.decode(ls.encode(px, order), order) == want

    def test_rgbw_is_four_bytes_an_led_on_the_wire_in_grbw(self):
        data = ls.encode([(0, 0, 0, 255)], "GRBW")   # W last: 0xFF
        body = data[1:-len(ls._TAIL)]
        assert len(body) == 16
        assert body[:12] == bytes([0x88] * 12) and body[12:] == bytes([0xCC] * 4)
        # an RGB order drops w
        assert len(ls.encode([(0, 0, 0, 255)], "GRB")) == 1 + 12 + len(ls._TAIL)

    def test_validate_config(self):
        assert ls.validate_config("a", {"bus": "spi0", "count": 60}) == []
        problems = ls.validate_config("a", {"bus": "spi9", "count": 0, "order": "XYZ"})
        assert len(problems) == 3
        assert ls.validate_config("a", "nope")

    def test_every_bus_claims_its_data_pin(self):
        for bus in ls.BUSES.values():
            assert bus["data_gpio"] in bus["claims"]


class TestLedStrip:
    def test_set_show_and_lit(self):
        st = ls.LedStrip("a", {"bus": "spi0", "count": 5, "mock": True})
        st.set(2, 3, (10, 20, 30))
        ts = st.show()
        assert st.lit() == 2 and ts == st.last_shown_ns
        assert ls.decode(st.driver.frames[-1][1]) == [
            (0, 0, 0), (10, 20, 30), (10, 20, 30), (0, 0, 0), (0, 0, 0)]
        st.set(4, None, (1, 1, 1, 9))          # an RGB strip drops w
        assert st.pixels[3:] == [(1, 1, 1, 0), (1, 1, 1, 0)]

    def test_frame_too_big_for_one_transfer_is_refused(self):
        drv = ls.MockDriver()
        drv.bufsiz = 100
        with pytest.raises(ValueError, match=r"spidev\.bufsiz"):
            ls.LedStrip("a", {"bus": "spi0", "count": 60}, driver=drv)
        assert drv.closed


# ---------------------------------------------------------------------------
# The TTL module
# ---------------------------------------------------------------------------

STRIPS = {"left": {"bus": "spi0", "count": 10, "mock": True},
          "right": {"bus": "spi3", "count": 4, "mock": True, "label": "Right cue"}}


def _ttl_with_strips(tmp_path, strips=STRIPS, pins=(17,), protocol=None, start_at=None):
    pin_objs = [_output_pin(p) for p in pins]
    m = _make_ttl(
        pin_configs={p: {"mode": "scheduled"} for p in pins},
        output_pins=pin_objs, scheduled_pins=list(pins),
        _protocol_thread=None, _protocol_stop=threading.Event(),
        _protocol_status={"running": False}, _protocol_error=None,
        module_id="ttl_test", led_strips={}, _led_strip_errors={},
        _led_test_stop=threading.Event(),
    )
    values = {"ttl.active_logic": "active_high", "ttl.led_strips": strips}
    m.config.get.side_effect = lambda k, d=None: values.get(k, d)
    m._open_led_strips()
    rec = tmp_path / "recordings" / "pending"
    rec.mkdir(parents=True, exist_ok=True)
    m.facade.get_recording_folder.return_value = str(rec)
    m.facade.get_current_session_name.return_value = "sessA"
    m.recording = MagicMock()
    m.recording.recording_intended_start_at = start_at
    m.recording.recording_start_time = start_at or time.time()
    m.recording.session_protocol = protocol
    m.recording.session_protocol_start_at = None
    csv_path = rec / "sessA_ttl_test_(0_20261201-120000).csv"
    m._open_ttl_file(str(csv_path))
    m.is_recording = True
    return m, pin_objs, csv_path


def _led_rows(csv_path):
    path = csv_path.with_name(csv_path.stem + "_leds.csv")
    lines = path.read_text().splitlines()
    assert lines[0].startswith("Timestamp_nanoseconds,strip,first,last,r,g,b")
    return [line.split(",") for line in lines[1:]]


class TestOpenStrips:
    def test_mock_strips_open_off_and_are_reported(self, tmp_path):
        m, _, _ = _ttl_with_strips(tmp_path)
        assert set(m.led_strips) == {"left", "right"}
        assert m._led_strip_errors == {}
        assert m._check_led_strips()[0] is True
        assert m._led_strip_counts() == {"left": 10, "right": 4}
        # opened all off
        assert ls.decode(m.led_strips["left"].driver.frames[-1][1]) == [(0, 0, 0)] * 10
        reported = [c for c in m.config.set.call_args_list
                    if c.args[0] == "led_strip_status"][-1]
        assert reported.kwargs == {"persist": False}
        assert reported.args[1]["strips"]["right"]["data_gpio"] == 6

    def test_bus_pins_used_as_ttl_pins_refuse_the_strip(self, tmp_path):
        m, _, _ = _ttl_with_strips(tmp_path, pins=(10, 17))
        assert "left" not in m.led_strips and "right" in m.led_strips
        assert "GPIO 10 is a TTL pin" in m._led_strip_errors["left"]
        ok, msg = m._check_led_strips()
        assert not ok and "left" in msg

    def test_one_bus_per_strip(self, tmp_path):
        m, _, _ = _ttl_with_strips(tmp_path, strips={
            "a": {"bus": "spi0", "count": 3, "mock": True},
            "b": {"bus": "spi0", "count": 3, "mock": True}})
        assert list(m.led_strips) == ["a"]
        assert "already used" in m._led_strip_errors["b"]

    def test_missing_spi_device_names_the_overlay(self, tmp_path):
        with patch.object(ttl_module.os.path, "exists", return_value=False):
            m, _, _ = _ttl_with_strips(tmp_path, strips={
                "a": {"bus": "spi1", "count": 3}})
        assert m.led_strips == {}
        assert "dtoverlay=spi1-1cs" in m._led_strip_errors["a"]

    def test_led_csv_opens_with_the_ttl_one_and_rotates(self, tmp_path):
        m, _, csv_path = _ttl_with_strips(tmp_path)
        led_csv = str(csv_path.with_name(csv_path.stem + "_leds.csv"))
        assert m.current_led_filename == led_csv
        m.facade.add_session_file.assert_any_call(led_csv)
        m.current_ttl_events_filename = str(csv_path)
        m._get_ttl_filename = MagicMock(return_value=str(tmp_path / "next.csv"))
        m._start_next_recording_segment()
        m.facade.stage_file_for_export.assert_any_call(led_csv)
        assert m.current_led_filename == str(tmp_path / "next_leds.csv")


class TestLedProtocol:
    def _run(self, m, csv_path, timeout=3.0):
        m._start_protocol(m._expand_protocol(), str(csv_path))
        m._protocol_thread.join(timeout)
        assert not m._protocol_thread.is_alive()

    def test_cues_shown_on_time_beside_the_edges(self, tmp_path):
        t0 = time.time() + 0.05
        m, pins, csv_path = _ttl_with_strips(tmp_path, protocol=_proto(
            {"at_s": 0, "action": "pulse", "params": {"pin": 17, "width_s": 0.05}},
            {"at_s": 0, "action": "leds", "params": {"strip": "left", "color": "#ff0000",
                                                     "last": 3, "duration_s": 0.1}},
            {"at_s": 0.05, "action": "leds", "params": {"strips": ["left", "right"],
                                                        "color": "#0000ff", "first": 4,
                                                        "brightness": 0.5}},
        ), start_at=t0)
        self._run(m, csv_path)
        rows = _led_rows(csv_path)
        # (strip, first, last, r, g, b, source)
        got = [(r[1], r[2], r[3], r[4], r[5], r[6], r[8]) for r in rows]
        assert got[:4] == [
            ("left", "1", "3", "255", "0", "0", "protocol"),
            ("left", "4", "10", "0", "0", "128", "protocol"),
            ("right", "4", "4", "0", "0", "128", "protocol"),
            ("left", "1", "3", "0", "0", "0", "protocol off"),
        ]
        planned = [0, 0.05, 0.05, 0.1]
        for row, t in zip(rows, planned):
            late = int(row[0]) / 1e9 - (t0 + t)
            assert -0.0005 < late < 0.02
            assert float(row[9]) == pytest.approx(late * 1000, abs=0.01)
        # all_inactive: both strips off at the end, logged
        assert [r[8] for r in rows[4:]] == ["protocol end", "protocol end"]
        assert m.led_strips["left"].lit() == 0 and m.led_strips["right"].lit() == 0
        st = m.protocol_status()
        assert st["finished"] and st["led_fired"] == 4 and st["fired"] == 2
        record = json.loads(csv_path.with_name(csv_path.stem + "_protocol.json")
                            .read_text())
        assert len(record["led_cues"]) == 4
        assert record["led_strips"]["right"]["label"] == "Right cue"

    def test_hold_end_state_leaves_them_lit_until_the_recording_stops(self, tmp_path):
        m, _, csv_path = _ttl_with_strips(tmp_path, protocol=_proto(
            {"at_s": 0, "action": "leds", "params": {"strip": "left", "color": "#00ff00"}},
            end_state="hold"), start_at=time.time())
        self._run(m, csv_path)
        assert m.led_strips["left"].lit() == 10
        m._leds_all_off("recording stopped")
        assert m.led_strips["left"].lit() == 0
        assert _led_rows(csv_path)[-1][8] == "recording stopped"

    def test_stop_mid_protocol_turns_them_off(self, tmp_path):
        m, _, csv_path = _ttl_with_strips(tmp_path, protocol=_proto(
            {"at_s": 0, "action": "leds", "params": {"strip": "left", "color": "#ffffff"}},
            {"at_s": 30, "action": "leds", "params": {"strip": "left", "color": "#ff0000"}},
            end_state="hold"), start_at=time.time())
        m._start_protocol(m._expand_protocol(), str(csv_path))
        deadline = time.time() + 2
        while m.led_strips["left"].lit() == 0 and time.time() < deadline:
            time.sleep(0.01)
        m._stop_protocol()
        assert not m._protocol_thread or not m._protocol_thread.is_alive()
        assert m.led_strips["left"].lit() == 0
        assert _led_rows(csv_path)[-1][8] == "protocol stopped"
        assert not m.protocol_status()["finished"]

    def test_unknown_strip_refuses_the_protocol(self, tmp_path):
        m, _, _ = _ttl_with_strips(tmp_path, protocol=_proto(
            {"at_s": 0, "action": "leds", "params": {"strip": "middle", "color": "#ffffff"}}))
        exp = m._expand_protocol()
        assert not exp.ok and "no LED strip 'middle'" in exp.errors[0]

    def test_resume_restores_the_strips(self, tmp_path):
        t0 = time.time() - 10
        m, _, csv_path = _ttl_with_strips(tmp_path, protocol=_proto(
            {"at_s": 1, "action": "leds", "params": {"strip": "left", "color": "#ff0000",
                                                     "last": 2}},
            {"at_s": 2, "action": "leds", "params": {"strip": "left", "color": "#00ff00",
                                                     "first": 2, "last": 2}},
            {"at_s": 10.6, "action": "leds", "params": {"strip": "left", "color": "#0000ff",
                                                        "first": 5, "last": 5}},
            end_state="hold"))
        m.recording.session_protocol_start_at = t0   # a re-arm 10 s in
        self._run(m, csv_path)
        assert m.protocol_status()["resumed"]
        assert m.protocol_status()["led_missed"] == 2
        px = m.led_strips["left"].pixels
        assert px[0] == (255, 0, 0, 0) and px[1] == (0, 255, 0, 0)
        assert px[4] == (0, 0, 255, 0)
        assert _led_rows(csv_path)[0][8] == "protocol resume"

    def test_bench_test_of_an_led_only_protocol(self, tmp_path):
        m, _, csv_path = _ttl_with_strips(tmp_path)
        m.is_recording = False
        r = m.test_protocol(_proto(
            {"at_s": 0, "action": "leds", "params": {"strip": "right", "color": "#ffffff",
                                                     "duration_s": 0.05}}))
        assert r["result"] == "success" and r["led_cues"] == 2 and r["strips"] == ["right"]
        m._protocol_thread.join(3)
        statuses = [c.args[0] for c in m.facade.send_status.call_args_list
                    if c.args and c.args[0].get("type") == "ttl_protocol_test"]
        assert [s["state"] for s in statuses] == ["running", "finished"]
        assert statuses[-1]["led_fired"] == 2
        assert _led_rows(csv_path) == []     # a bench test logs nothing


class TestTestLedStrip:
    def test_lights_then_turns_off(self, tmp_path):
        m, _, _ = _ttl_with_strips(tmp_path)
        m.is_recording = False
        r = m.test_led_strip("left", color="#ff8000", brightness=0.5, seconds=0.05)
        assert r["result"] == "success" and r["rgb"] == [128, 64, 0]
        assert m.led_strips["left"].lit() == 10
        m._led_test_thread.join(2)
        assert m.led_strips["left"].lit() == 0

    def test_stop_turns_off_early(self, tmp_path):
        m, _, _ = _ttl_with_strips(tmp_path)
        m.is_recording = False
        m.test_led_strip("left", seconds=10)
        assert m.led_strips["left"].lit() == 10
        assert m.stop_led_test()["result"] == "success"
        assert m.led_strips["left"].lit() == 0
        assert m._led_test_thread is None

    def test_last_led_only(self, tmp_path):
        m, _, _ = _ttl_with_strips(tmp_path)
        m.is_recording = False
        assert m.test_led_strip("left", first=10, last=10, seconds=10)["result"] == "success"
        assert m.led_strips["left"].lit() == 1
        m.stop_led_test()

    def test_stop_refused_while_recording(self, tmp_path):
        m, _, _ = _ttl_with_strips(tmp_path)
        assert m.stop_led_test()["result"] == "error"

    def test_refusals(self, tmp_path):
        m, _, _ = _ttl_with_strips(tmp_path)
        assert m.test_led_strip("left")["result"] == "error"      # recording
        m.is_recording = False
        assert "middle" in m.test_led_strip("middle")["message"]
        assert "#rrggbb" in m.test_led_strip("left", color="red")["message"]

    def test_status_command(self, tmp_path):
        m, _, _ = _ttl_with_strips(tmp_path, pins=(10,))
        r = m.led_strip_status()
        assert list(r["strips"]) == ["right"] and "left" in r["errors"]
        assert r["buses"]["spi0"]["data_gpio"] == 10


# ---------------------------------------------------------------------------
# PIO strips (ws2812-pio) and RGBW (bench findings 2026-12-05)
# ---------------------------------------------------------------------------

PIO_STRIP = {"driver": "pio", "gpio": 4, "device": "/dev/leds0", "count": 3,
             "rgbw": True}


class TestPioConfig:
    def test_validate(self):
        assert ls.validate_config("a", PIO_STRIP) == []
        bad = {"driver": "pio", "gpio": 28, "device": "/dev/leds4", "count": 3,
               "rgbw": "yes"}
        problems = ls.validate_config("a", bad)
        assert len(problems) == 3
        assert any("gpio must be 0-27" in p for p in problems)
        assert ls.validate_config("a", {"driver": "dma", "count": 3})
        # no bus or order needed for PIO; no driver key means SPI
        assert ls.validate_config("a", {"bus": "spi0", "count": 3, "order": "GRBW"}) == []

    def test_resources_and_boot_line(self):
        res = ls.resources(PIO_STRIP)
        assert res["claims"] == [4] and res["data_gpio"] == 4
        assert res["boot_config"] == [
            "dtoverlay=ws2812-pio,gpio=4,num_leds=3,brightness=255,rgbw=on"]
        rgb = ls.resources({**PIO_STRIP, "rgbw": False})
        assert not rgb["boot_config"][0].endswith("rgbw=on")
        assert ls.is_rgbw(PIO_STRIP) and ls.is_rgbw({"bus": "spi0", "order": "GRBW"})
        assert not ls.is_rgbw({"bus": "spi0", "count": 3})


class TestPioStrip:
    def test_frames_are_rgbw_bytes_with_no_spi_encoding(self):
        st = ls.LedStrip("a", {**PIO_STRIP, "mock": True})
        st.set(2, 2, (255, 0, 0))
        st.set(3, 3, (0, 0, 0, 255))
        st.show()
        data = st.driver.frames[-1][1]
        assert data == bytes([0, 0, 0, 0, 255, 0, 0, 0, 0, 0, 0, 255])
        assert st.decode_frame(data) == [(0, 0, 0, 0), (255, 0, 0, 0), (0, 0, 0, 255)]
        assert st.lit() == 2 and st.bus is None and st.data_gpio == 4

    def test_rgb_pio_strip_still_writes_four_bytes_but_drops_w(self):
        st = ls.LedStrip("a", {**PIO_STRIP, "rgbw": False, "mock": True})
        st.fill((1, 2, 3, 200))
        st.show()
        assert st.driver.frames[-1][1] == bytes([1, 2, 3, 0] * 3)

    @pytest.mark.skipif(not hasattr(ls.os, "pwrite"), reason="no os.pwrite")
    def test_driver_writes_each_frame_whole_at_offset_zero(self, tmp_path):
        dev = tmp_path / "leds0"
        dev.write_bytes(b"")
        drv = ls.PioDriver(str(dev))
        drv.write(bytes([1, 2, 3, 4] * 3))
        drv.write(bytes([9, 9, 9, 9] * 3))
        drv.close()
        assert dev.read_bytes() == bytes([9, 9, 9, 9] * 3)

    def test_driver_falls_back_to_plain_writes_on_a_stream_device(self, tmp_path):
        import errno
        dev = tmp_path / "leds0"
        dev.write_bytes(b"")
        drv = ls.PioDriver(str(dev))

        def espipe(*a):
            raise OSError(errno.ESPIPE, "Illegal seek")

        with patch.object(ls.os, "pwrite", espipe, create=True):
            drv.write(b"\x01\x02\x03\x04")
            drv.write(b"\x05\x06\x07\x08")
        drv.close()
        assert dev.read_bytes() == b"\x01\x02\x03\x04\x05\x06\x07\x08"
        assert drv._positional is False


PIO_STRIPS = {"cue": {**PIO_STRIP, "mock": True, "count": 4, "label": "Cue"},
              "rgb": {"driver": "pio", "gpio": 5, "device": "/dev/leds1", "count": 2,
                      "mock": True}}


class TestPioInTheModule:
    def test_open_and_report(self, tmp_path):
        m, _, _ = _ttl_with_strips(tmp_path, strips=PIO_STRIPS)
        assert set(m.led_strips) == {"cue", "rgb"} and m._led_strip_errors == {}
        ok, msg = m._check_led_strips()
        assert ok and "cue (4 RGBW on PIO /dev/leds0, mock)" in msg
        reported = [c for c in m.config.set.call_args_list
                    if c.args[0] == "led_strip_status"][-1].args[1]
        assert reported["strips"]["cue"]["driver"] == "pio"
        assert reported["strips"]["cue"]["rgbw"] is True
        assert reported["strips"]["cue"]["data_gpio"] == 4
        assert reported["pio"]["devices"][0] == "/dev/leds0"

    def test_gpio_used_as_a_ttl_pin_refuses_the_strip(self, tmp_path):
        m, _, _ = _ttl_with_strips(tmp_path, strips=PIO_STRIPS, pins=(4, 17))
        assert "cue" not in m.led_strips and "rgb" in m.led_strips
        assert "GPIO 4 is a TTL pin" in m._led_strip_errors["cue"]
        assert "another GPIO" in m._led_strip_errors["cue"]

    def test_pio_gpio_inside_an_spi_bus_is_refused(self, tmp_path):
        m, _, _ = _ttl_with_strips(tmp_path, strips={
            "spi": {"bus": "spi3", "count": 3, "mock": True},   # claims 4-7
            "pio": {**PIO_STRIP, "mock": True}})
        assert list(m.led_strips) == ["spi"]
        assert "already used by strip 'spi'" in m._led_strip_errors["pio"]

    def test_one_strip_per_device(self, tmp_path):
        m, _, _ = _ttl_with_strips(tmp_path, strips={
            "a": {**PIO_STRIP, "mock": True},
            "b": {**PIO_STRIP, "gpio": 12, "mock": True}})
        assert list(m.led_strips) == ["a"]
        assert "/dev/leds0 is already used" in m._led_strip_errors["b"]

    def test_missing_device_names_the_overlay_line(self, tmp_path):
        with patch.object(ttl_module.os.path, "exists", return_value=False):
            m, _, _ = _ttl_with_strips(tmp_path, strips={"a": PIO_STRIP})
        why = m._led_strip_errors["a"]
        assert "dtoverlay=ws2812-pio,gpio=4,num_leds=3,brightness=255,rgbw=on" in why
        assert "num_leds must match" in why

    def test_white_reaches_rgbw_strips_and_the_csv(self, tmp_path):
        t0 = time.time() + 0.05
        m, _, csv_path = _ttl_with_strips(tmp_path, strips=PIO_STRIPS, protocol=_proto(
            {"at_s": 0, "action": "leds", "params": {"strips": ["cue", "rgb"],
                                                     "color": "#ff0000", "white": 1,
                                                     "brightness": 0.5}},
            end_state="hold"), start_at=t0)
        TestLedProtocol()._run(m, csv_path)
        assert m.led_strips["cue"].pixels == [(128, 0, 0, 128)] * 4
        assert m.led_strips["rgb"].pixels == [(128, 0, 0, 0)] * 2
        frame = m.led_strips["cue"].driver.frames[-1][1]
        assert frame == bytes([128, 0, 0, 128] * 4)
        header = csv_path.with_name(csv_path.stem + "_leds.csv").read_text() \
            .splitlines()[0]
        assert header.endswith(",late_ms,w")
        rows = {r[1]: r for r in _led_rows(csv_path)}
        assert rows["cue"][4:7] == ["128", "0", "0"] and rows["cue"][10] == "128"
        assert rows["rgb"][10] == "0"            # what an RGB strip was sent
        record = json.loads(csv_path.with_name(csv_path.stem + "_protocol.json")
                            .read_text())
        assert record["led_strips"]["cue"]["driver"] == "pio"
        assert record["led_cues"][0]["white"] == 1

    def test_resume_restores_white(self, tmp_path):
        t0 = time.time() - 10
        m, _, csv_path = _ttl_with_strips(tmp_path, strips=PIO_STRIPS, protocol=_proto(
            {"at_s": 1, "action": "leds", "params": {"strip": "cue", "color": "#000000",
                                                     "white": 1, "last": 2}},
            {"at_s": 10.5, "action": "leds", "params": {"strip": "cue",
                                                        "color": "#00ff00",
                                                        "first": 4}},
            end_state="hold"))
        m.recording.session_protocol_start_at = t0
        TestLedProtocol()._run(m, csv_path)
        px = m.led_strips["cue"].pixels
        assert px[:2] == [(0, 0, 0, 255)] * 2 and px[3] == (0, 255, 0, 0)
        resume = _led_rows(csv_path)[0]
        assert resume[8] == "protocol resume" and resume[10] == "-1"

    def test_bench_light_with_white(self, tmp_path):
        m, _, _ = _ttl_with_strips(tmp_path, strips=PIO_STRIPS)
        m.is_recording = False
        r = m.test_led_strip("cue", color="#000000", white=1, seconds=0.05)
        assert r["result"] == "success" and r["rgbw"] == [0, 0, 0, 255]
        assert m.led_strips["cue"].lit() == 4
        m._led_test_thread.join(2)
        assert m.led_strips["cue"].lit() == 0
        assert "white must be at most 1" in m.test_led_strip("cue", white=2)["message"]


# ---------------------------------------------------------------------------
# Boot config written by saviour-config (led_strip.py CLI)
# ---------------------------------------------------------------------------

_PIO_A = {"driver": "pio", "gpio": 4, "device": "/dev/leds0", "count": 60, "rgbw": True}
_PIO_B = {"driver": "pio", "gpio": 17, "device": "/dev/leds1", "count": 8}


class TestBootConfig:
    def test_lines_in_device_order_and_bad_strips_skipped(self):
        lines = ls.boot_lines({"b": _PIO_B, "a": _PIO_A, "bad": {"driver": "pio"},
                               "s": {"bus": "spi0", "count": 5}})
        assert lines == [
            "dtoverlay=ws2812-pio,gpio=4,num_leds=60,brightness=255,rgbw=on",
            "dtoverlay=ws2812-pio,gpio=17,num_leds=8,brightness=255",
            "dtparam=spi=on", "dtoverlay=spi0-1cs,no_miso"]

    def test_block_written_replaced_and_removed(self):
        base = "dtparam=audio=on\n[cm5]\ndtoverlay=dwc2\n[all]\n"
        one = ls.rewrite_boot_config(base, ["L1"])
        assert one.endswith(f"\n\n{ls.BOOT_BLOCK_BEGIN}\n[all]\nL1\n{ls.BOOT_BLOCK_END}\n")
        two = ls.rewrite_boot_config(one, ["L2"])
        assert "L1" not in two and two.count(ls.BOOT_BLOCK_BEGIN) == 1
        assert ls.rewrite_boot_config(two, ["L2"]) == two          # idempotent
        assert ls.rewrite_boot_config(two, []) == base

    def test_hand_written_pio_line_commented_out(self):
        text = "dtoverlay=ws2812-pio,gpio=4,num_leds=10\n"
        out = ls.rewrite_boot_config(text, ls.boot_lines({"a": _PIO_A}))
        assert out.startswith("# dtoverlay=ws2812-pio,gpio=4,num_leds=10")
        assert out.count("\ndtoverlay=ws2812-pio") == 1

    def test_add_pio_strip_takes_free_device_and_drops_the_pin(self):
        cfg = {"ttl": {"pins": {"4": {"mode": "scheduled"}, "5": {}},
                       "led_strips": {"other": _PIO_A | {"gpio": 6}}}}
        ls.add_pio_strip(cfg, "led", 4, 30, False)
        assert cfg["ttl"]["led_strips"]["led"]["device"] == "/dev/leds1"
        assert list(cfg["ttl"]["pins"]) == ["5"]
        with pytest.raises(ValueError):
            ls.add_pio_strip(cfg, "x", 40, 30, False)

    def test_cli_sync_reports_a_change(self, tmp_path):
        conf, boot = tmp_path / "active.json", tmp_path / "config.txt"
        conf.write_text(json.dumps({"ttl": {"led_strips": {"a": _PIO_A}}}))
        boot.write_text("[all]\n")
        assert ls._main(["boot-sync", str(conf), str(boot)]) == 3
        assert "gpio=4,num_leds=60" in boot.read_text()
        assert ls._main(["boot-sync", str(conf), str(boot)]) == 0
        assert ls._main(["boot-sync", str(conf), str(boot), "--none"]) == 3
        assert boot.read_text() == "[all]\n"


class TestModuleWritesBootConfig:
    """The module writes the strips' boot lines itself (as root) and reports
    a reboot as needed until the Pi restarts (flag on /run)."""

    def _paths(self, tmp_path):
        boot = tmp_path / "config.txt"
        boot.write_text("[all]\n")
        return boot, tmp_path / "run" / "flag"

    def test_new_strip_writes_lines_and_asks_for_a_reboot(self, tmp_path):
        boot, flag = self._paths(tmp_path)
        strips = {"cue": {"driver": "pio", "gpio": 4, "device": "/dev/leds0",
                          "count": 60, "rgbw": True}}
        real_exists = ttl_module.os.path.exists
        with patch.object(ttl_module.TTLModule, "BOOT_CONFIG_TXT", str(boot)), \
                patch.object(ttl_module.TTLModule, "LED_REBOOT_FLAG", str(flag)), \
                patch.object(ttl_module.os, "geteuid", return_value=0), \
                patch.object(ttl_module.os.path, "exists",
                             side_effect=lambda p: False if p.startswith("/dev/leds")
                             else real_exists(p)):
            m, _, _ = _ttl_with_strips(tmp_path, strips=strips)
            assert "gpio=4,num_leds=60,brightness=255,rgbw=on" in boot.read_text()
            assert m._led_reboot_required()
            assert "reboot the module" in m._led_strip_errors["cue"]
            info = m._led_strip_info()
            assert info["reboot_required"] is True

    def test_simulated_strips_need_no_boot_lines(self, tmp_path):
        boot, flag = self._paths(tmp_path)
        with patch.object(ttl_module.TTLModule, "BOOT_CONFIG_TXT", str(boot)), \
                patch.object(ttl_module.TTLModule, "LED_REBOOT_FLAG", str(flag)), \
                patch.object(ttl_module.os, "geteuid", return_value=0):
            m, _, _ = _ttl_with_strips(tmp_path, strips=PIO_STRIPS)
        assert boot.read_text() == "[all]\n" and not flag.exists()
        assert set(m.led_strips) == {"cue", "rgb"}

    def test_not_root_leaves_the_file_alone(self, tmp_path):
        boot, flag = self._paths(tmp_path)
        strips = {"cue": {"driver": "pio", "gpio": 4, "device": "/dev/leds0", "count": 6}}
        with patch.object(ttl_module.TTLModule, "BOOT_CONFIG_TXT", str(boot)), \
                patch.object(ttl_module.TTLModule, "LED_REBOOT_FLAG", str(flag)), \
                patch.object(ttl_module.os, "geteuid", return_value=1000):
            _ttl_with_strips(tmp_path, strips=strips)
        assert boot.read_text() == "[all]\n"


# ---------------------------------------------------------------------------
# Kernel node numbering, forced off, write spacing (rig 2026-12-07: GPIO 17
# came up as /dev/leds0 and GPIO 4 as /dev/leds1, the reverse of the lines)
# ---------------------------------------------------------------------------

KERNEL_LOG = (
    "rp1-pio 1f00178000.pio: Created instance as pio0\n"
    "ws2812-pio-rp1 ws2812_pio@11: Instantiated 60 LEDs on GPIO 17 as /dev/leds0\n"
    "ws2812-pio-rp1 ws2812_pio@4: Instantiated 60 LEDs on GPIO 4 as /dev/leds1\n")


class TestKernelPioNodes:
    def test_parse_log(self):
        assert ls.parse_pio_log(KERNEL_LOG) == {
            17: {"device": "/dev/leds0", "count": 60},
            4: {"device": "/dev/leds1", "count": 60}}
        assert ls.parse_pio_log("") == {}

    def test_strips_open_the_node_the_kernel_made_for_their_gpio(self, tmp_path):
        m, _, _ = _ttl_with_strips(tmp_path, strips={}, pins=())
        values = {"ttl.active_logic": "active_high", "ttl.led_strips": {
            "a": {**PIO_STRIP, "count": 60, "device": "/dev/leds0"},
            "b": {**PIO_STRIP, "gpio": 17, "count": 60, "device": "/dev/leds1"}}}
        m.config.get.side_effect = lambda k, d=None: values.get(k, d)
        m._kernel_pio_devices = lambda: ls.parse_pio_log(KERNEL_LOG)
        opened = {}
        def fake_strip(name, cfg):
            opened[name] = cfg["device"]
            return MagicMock(count=60, rgbw=True, mock=False, data_gpio=cfg["gpio"])
        with patch.object(ttl_module.os.path, "exists", return_value=True), \
                patch.object(ttl_module.led_strip, "LedStrip", side_effect=fake_strip):
            m._open_led_strips()
        assert opened == {"a": "/dev/leds1", "b": "/dev/leds0"}


class TestForcedOff:
    def test_off_blanks_a_strip_the_software_thinks_is_off(self, tmp_path):
        m, _, _ = _ttl_with_strips(tmp_path)
        m.is_recording = False
        st = m.led_strips["left"]
        writes = []
        st.show = lambda: writes.append(st.lit()) or 0
        assert st.lit() == 0
        assert m.stop_led_test()["result"] == "success"
        assert writes == [0, 0]          # blanked twice although "already off"

    def test_all_strips_lit_together(self, tmp_path):
        m, _, _ = _ttl_with_strips(tmp_path, pins=())
        m.is_recording = False
        r = m.test_led_strip(None, color="#00ff00", seconds=10)
        assert r["result"] == "success" and set(r["strips"]) == {"left", "right"}
        assert all(st.lit() for st in m.led_strips.values())
        m.stop_led_test()
        assert not any(st.lit() for st in m.led_strips.values())

    def test_only_last_led_of_each_strip(self, tmp_path):
        m, _, _ = _ttl_with_strips(tmp_path, pins=())
        m.is_recording = False
        assert m.test_led_strip(None, only="last", seconds=10)["result"] == "success"
        for st in m.led_strips.values():
            assert st.lit() == 1 and st.pixels[-1] != ls.OFF
        m.stop_led_test()
        assert "only must be" in m.test_led_strip(None, only="middle")["message"]


class TestPioWriteSpacing:
    def test_writes_to_different_nodes_are_spaced(self, tmp_path):
        a, b = tmp_path / "a", tmp_path / "b"
        a.write_bytes(b""), b.write_bytes(b"")
        da, db = ls.PioDriver(str(a)), ls.PioDriver(str(b))
        t0 = time.monotonic()
        for _ in range(3):
            da.write(b"\0" * 8)
            db.write(b"\0" * 8)
        assert time.monotonic() - t0 >= 5 * ls.PioDriver.MIN_GAP_S * 0.9
        da.close(), db.close()


class TestMonitorStreamLedRows:
    """The TTL monitor stream draws each LED strip's colour (it showed only
    pin traces, so a strip's state wasn't visible there)."""

    def _module(self, tmp_path):
        import collections
        m, _pins, _csv = _ttl_with_strips(tmp_path)
        m.pin_state_buffers = {}
        m.pin_state_lock = threading.Lock()
        m.led_state_buffers = {}
        m.MONITOR_COLS = 50
        m.logger = MagicMock()
        m.pin_state_buffers[17] = collections.deque([False] * 10, maxlen=50)
        return m

    def test_samples_mean_colour_and_off(self, tmp_path):
        m = self._module(tmp_path)
        m.led_strips["left"].set(1, 5, (255, 0, 0))
        with m.pin_state_lock:
            m._sample_led_strips()
        col, frac = m.led_state_buffers["left"][-1]
        assert col == (0, 0, 255)          # BGR red
        assert frac == 0.5
        assert m.led_state_buffers["right"][-1] == (None, 0.0)

    def test_dim_led_still_shows_its_hue(self):
        b, g, r = ttl_module.TTLModule._led_display_bgr((0, 0, 10, 0))
        assert b > 40 and r == 0 and g == 0

    def test_frame_has_strip_colour(self, tmp_path):
        import cv2
        import numpy as np
        m = self._module(tmp_path)
        m.led_strips["left"].fill((0, 255, 0))
        for _ in range(5):
            with m.pin_state_lock:
                m._sample_led_strips()
        img = cv2.imdecode(np.frombuffer(m._render_monitor_frame(), np.uint8),
                           cv2.IMREAD_COLOR)
        green = (img[:, :, 1] > 200) & (img[:, :, 0] < 60) & (img[:, :, 2] < 60)
        assert green.sum() > 500
