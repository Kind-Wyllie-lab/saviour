"""Front-panel status light (src/modules/status_led.py)."""

import pytest

from src.modules.status_led import BLINK, OFF, ON, StatusLed, parse_pin, pins_in_use


class FakeLed:
    def __init__(self, pin, active_high):
        self.pin, self.active_high = pin, active_high
        self.calls = []
        self.closed = False

    def on(self):
        self.calls.append("on")

    def off(self):
        self.calls.append("off")

    def blink(self, on_time, off_time):
        self.calls.append("blink")

    def close(self):
        self.closed = True


def _led(cfg, state="off", make=None):
    made = []

    def make_led(pin, active_high):
        if make:
            return make(pin, active_high)
        made.append(FakeLed(pin, active_high))
        return made[-1]

    box = {"state": state}
    led = StatusLed(lambda k, d=None: cfg.get(k, d), lambda: box["state"],
                    make_led=make_led)
    return led, made, box


@pytest.mark.parametrize("value,pin", [
    (21, 21), ("21", 21), (" 4 ", 4), (None, None), ("", None), ("none", None),
    (0, None), (1, None), (28, None), (True, None), ("x", None), (2, 2), (27, 27),
])
def test_parse_pin(value, pin):
    assert parse_pin(value) == pin


def test_no_pin_no_gpio():
    led, made, _ = _led({})
    led.update()
    assert made == []


def test_follows_recording_and_fault_state():
    led, made, box = _led({"module.status_led_pin": 21})
    led.update()
    (fake,) = made
    assert fake.pin == 21 and fake.active_high
    assert fake.calls == ["off"]
    box["state"] = ON
    led.update()
    led.update()                         # unchanged state: no repeat write
    box["state"] = BLINK
    led.update()
    box["state"] = OFF
    led.update()
    assert fake.calls == ["off", "on", "blink", "off"]


def test_active_low_and_pin_change_reopen():
    cfg = {"module.status_led_pin": "21", "module.status_led_active_low": True}
    led, made, box = _led(cfg, state=ON)
    led.update()
    assert made[0].active_high is False and made[0].calls == ["on"]
    cfg["module.status_led_pin"] = 22
    led.update()
    assert made[0].closed and made[0].calls[-1] == "off"
    assert made[1].pin == 22 and made[1].calls == ["on"]   # state re-applied
    cfg["module.status_led_pin"] = None
    led.update()
    assert made[1].closed and len(made) == 2


def test_refuses_a_pin_another_feature_uses():
    cfg = {"module.status_led_pin": 17, "sync_pulse.buzzer_pin": 17}
    led, made, _ = _led(cfg)
    led.logger = type("L", (), {"errors": [], "info": lambda *a: None,
                                "error": lambda s, m: s.errors.append(m)})()
    led.update()
    led.update()
    assert made == []
    assert len(led.logger.errors) == 1          # logged once, not per poll


def test_ttl_pins_count_as_used():
    cfg = {"ttl.pins": {"19": {}, "26": {}}, "ttl.led_strips": {"18": {}},
           "sync_pulse.led_pin": 27}
    assert pins_in_use(lambda k, d=None: cfg.get(k, d)) == {18, 19, 26, 27}


def test_gpio_error_is_survivable():
    def boom(pin, active_high):
        raise RuntimeError("GPIO busy")
    led, _made, _ = _led({"module.status_led_pin": 21}, make=boom)
    led.update()                                 # no exception
    assert led._led is None


def test_start_stop_turns_the_light_off():
    led, made, _ = _led({"module.status_led_pin": 21}, state=ON)
    led.start()
    for _ in range(200):
        if made and made[0].calls:
            break
        __import__("time").sleep(0.01)
    led.stop()
    assert made[0].calls[0] == "on" and made[0].calls[-1] == "off"
    assert made[0].closed


def test_test_blinks_the_running_light_then_restores_state():
    led, made, box = _led({"module.status_led_pin": 21}, state=OFF)
    led.update()
    r = led.test(seconds=0.5)
    assert r["result"] == "success"
    assert made[0].calls[-1] == "blink"
    __import__("time").sleep(0.7)
    led.update()
    assert made[0].calls[-1] == "off"


def test_test_on_an_unsaved_pin_opens_it_only_for_the_test():
    led, made, _ = _led({})
    r = led.test(pin="22", seconds=0.5)
    assert r["result"] == "success" and made[0].pin == 22
    __import__("time").sleep(0.7)
    assert made[0].closed


def test_test_refuses_without_a_pin_or_on_a_used_pin():
    led, made, _ = _led({"sync_pulse.buzzer_pin": 17})
    assert led.test()["result"] == "error"
    assert led.test(pin=17)["result"] == "error"
    assert made == []
