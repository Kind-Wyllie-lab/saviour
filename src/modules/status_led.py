"""Front-panel status light on a GPIO, for any module type.

    module.status_led_pin   BCM pin (2-27); null / anything else = no light
    module.status_led_active_low   true when the LED is wired pin -> LED -> 3V3

On while the module records, a slow blink while it has a hardware fault
(no camera, no AudioMoth, ...), off otherwise. It polls the module's state
rather than hooking each start/stop path, so segment rotation, self-stops
and crash recovery all show without extra wiring; 0.5 s of lag is fine for
a panel light. Pin changes in the config take effect on the next poll.

Wiring: GPIO -> 330 ohm -> LED -> GND (about 4 mA for a red LED).
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable

POLL_S = 0.5
BLINK_S = 0.5
# GPIO0/1 are the HAT ID EEPROM lines: never a status light.
VALID_PINS = range(2, 28)

OFF, ON, BLINK, TEST = "off", "on", "blink", "test"
TEST_BLINK_S = 0.15


def parse_pin(value) -> int | None:
    """Config value -> BCM pin, or None for no light (null, "", "none",
    out of range, junk). The UI may store the pin as a string."""
    if isinstance(value, bool):
        return None
    try:
        pin = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return pin if pin in VALID_PINS else None


def pins_in_use(config_get: Callable) -> set[int]:
    """Pins the module's other GPIO features already claim."""
    used = set()
    for key in ("sync_pulse.buzzer_pin", "sync_pulse.led_pin"):
        pin = parse_pin(config_get(key, None))
        if pin is not None:
            used.add(pin)
    for key in ("ttl.pins", "ttl.led_strips"):
        section = config_get(key, None) or {}
        if isinstance(section, dict):
            used.update(p for p in map(parse_pin, section) if p is not None)
    return used


class StatusLed:
    """`get_config(key, default)` reads the module config; `get_state()`
    returns OFF / ON / BLINK. `make_led(pin, active_high)` builds the
    gpiozero-like output (tests pass a fake)."""

    def __init__(self, get_config: Callable, get_state: Callable[[], str],
                 make_led: Callable | None = None, logger=None):
        self._get_config = get_config
        self._get_state = get_state
        self._make_led = make_led or _gpiozero_led
        self.logger = logger or logging.getLogger(__name__)
        self._led = None
        self._pin: int | None = None
        self._active_high = True
        self._shown: str | None = None
        self._refused: tuple | None = None   # (pin, reason) logged once
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._test_until = 0.0

    # -- lifecycle --------------------------------------------------------
    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run, daemon=True, name="status-led")
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2)
        with self._lock:
            self._release()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.update()
            except Exception:  # noqa: BLE001 -- a panel light must never kill the module
                self.logger.exception("Status LED update failed")
            self._stop.wait(POLL_S)

    # -- test (config card button) -----------------------------------------
    def test(self, pin=None, seconds: float = 3.0) -> dict:
        """Fast blink for `seconds` so the wiring can be checked. `pin`
        (the card's unsaved choice) defaults to the configured one; a pin
        other than the running light's is opened just for the test."""
        seconds = max(0.5, min(float(seconds or 3.0), 10.0))
        pin = parse_pin(pin) if pin not in (None, "") else self._pin
        if pin is None:
            return {"result": "error", "message": "No status LED pin set"}
        with self._lock:
            if pin == self._pin and self._led is not None:
                self._test_until = time.monotonic() + seconds
                self._apply_locked()
                threading.Timer(seconds + 0.05, self.update).start()
                return {"result": "success",
                        "message": f"Blinking GPIO{pin} for {seconds:g} s"}
        if pin in pins_in_use(self._get_config):
            return {"result": "error",
                    "message": f"GPIO{pin} is used by sync_pulse or ttl"}
        active_high = not bool(self._get_config("module.status_led_active_low", False))
        try:
            led = self._make_led(pin, active_high)
        except Exception as e:  # noqa: BLE001
            return {"result": "error", "message": f"GPIO{pin}: {e}"}
        led.blink(on_time=TEST_BLINK_S, off_time=TEST_BLINK_S)

        def done():
            try:
                led.off()
                led.close()
            except Exception:  # noqa: BLE001
                pass
        threading.Timer(seconds, done).start()
        return {"result": "success", "message": f"Blinking GPIO{pin} for {seconds:g} s"}

    # -- one poll ---------------------------------------------------------
    def update(self) -> None:
        with self._lock:
            self._update_locked()

    def _update_locked(self) -> None:
        pin = parse_pin(self._get_config("module.status_led_pin", None))
        active_high = not bool(
            self._get_config("module.status_led_active_low", False))
        if pin != self._pin or active_high != self._active_high:
            self._release()
            self._pin, self._active_high = pin, active_high
            if pin is not None:
                self._open(pin, active_high)
        self._apply_locked()

    def _apply_locked(self) -> None:
        if self._led is None:
            return
        state = TEST if time.monotonic() < self._test_until else self._get_state()
        if state == self._shown:
            return
        if state == ON:
            self._led.on()
        elif state == BLINK:
            self._led.blink(on_time=BLINK_S, off_time=BLINK_S)
        elif state == TEST:
            self._led.blink(on_time=TEST_BLINK_S, off_time=TEST_BLINK_S)
        else:
            self._led.off()
        self._shown = state

    def _open(self, pin: int, active_high: bool) -> None:
        if pin in pins_in_use(self._get_config):
            self._refuse(pin, "the pin is already used by sync_pulse or ttl")
            return
        try:
            self._led = self._make_led(pin, active_high)
        except Exception as e:  # noqa: BLE001 -- busy pin, no GPIO chip, ...
            self._refuse(pin, str(e))
            return
        self._refused = None
        self._shown = None
        self.logger.info(f"Status LED on GPIO{pin}")

    def _refuse(self, pin: int, reason: str) -> None:
        if self._refused != (pin, reason):
            self.logger.error(f"Status LED not started on GPIO{pin}: {reason}")
            self._refused = (pin, reason)

    def _release(self) -> None:
        led, self._led, self._shown = self._led, None, None
        if led is None:
            return
        try:
            led.off()
            led.close()
        except Exception:  # noqa: BLE001
            pass


def _gpiozero_led(pin: int, active_high: bool):
    import gpiozero  # lazy: tests and dev machines without GPIO
    return gpiozero.LED(pin, active_high=active_high, initial_value=False)
