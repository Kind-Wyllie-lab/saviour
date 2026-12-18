"""Managed config.txt block (src/modules/boot_config.py) and the microphone
module's sync buzzer PWM line (_sync_buzzer_boot_config)."""

from unittest.mock import MagicMock, patch

from src.modules import boot_config as bc

B, E = "# >>> test", "# <<< test"
BASE = "dtparam=audio=on\n[cm5]\ndtoverlay=dwc2\n"


def test_block_added_last_under_all_and_replaced_then_removed():
    t1 = bc.rewrite_block(BASE, B, E, ["dtoverlay=pwm-pio,gpio=17"])
    assert t1.endswith(f"{B}\n[all]\ndtoverlay=pwm-pio,gpio=17\n{E}\n")
    assert t1.startswith(BASE)
    t2 = bc.rewrite_block(t1, B, E, ["dtoverlay=pwm-pio,gpio=13"])
    assert t2.count(B) == 1 and "gpio=17" not in t2 and "gpio=13" in t2
    assert bc.rewrite_block(t2, B, E, []) == BASE


def test_sync_block_reports_change_only_once(tmp_path):
    p = tmp_path / "config.txt"
    p.write_text(BASE)
    assert bc.sync_block(str(p), B, E, ["x=1"]) is True
    assert bc.sync_block(str(p), B, E, ["x=1"]) is False
    assert bc.sync_block(str(p), B, E, []) is True
    assert p.read_text() == BASE


# -- microphone module -------------------------------------------------------

import sys  # noqa: E402

try:
    import soundcard  # noqa: F401
except Exception:  # pragma: no cover
    sys.modules["soundcard"] = MagicMock()

from src.modules.variants.microphone import microphone_module as mm  # noqa: E402


def _mic(tmp_path, cfg):
    m = mm.AudiomothModule.__new__(mm.AudiomothModule)
    m.logger = MagicMock()
    stored = {}
    m.config = MagicMock()
    m.config.get.side_effect = lambda k, d=None: cfg.get(k, d)
    m.config.set.side_effect = lambda k, v, persist=True: stored.__setitem__(k, v)
    boot = tmp_path / "config.txt"
    boot.write_text(BASE)
    m.BOOT_CONFIG_TXT = str(boot)
    m.BUZZER_REBOOT_FLAG = str(tmp_path / "run" / "buzzer-reboot")
    return m, boot, stored


def _run(m, pwm_ready=False):
    with patch.object(mm.os, "geteuid", return_value=0), \
         patch.object(mm, "find_pio_pwm", return_value="/sys/pwmchip0" if pwm_ready else None):
        return m._sync_buzzer_boot_config()


def test_pwm_buzzer_writes_line_and_asks_for_reboot(tmp_path):
    m, boot, stored = _mic(tmp_path, {"sync_pulse.buzzer_pin": 17, "sync_pulse.drive": "pwm"})
    st = _run(m)
    assert "dtoverlay=pwm-pio,gpio=17" in boot.read_text()
    assert st["reboot_required"] and not st["pwm_ready"]
    assert stored["sync_pulse_status"]["boot_line"] == "dtoverlay=pwm-pio,gpio=17"


def test_after_reboot_pwm_ready_and_no_reboot_asked(tmp_path):
    m, boot, _ = _mic(tmp_path, {"sync_pulse.buzzer_pin": 17, "sync_pulse.drive": "pwm"})
    _run(m)
    st = _run(m, pwm_ready=True)
    assert st["pwm_ready"] and not st["reboot_required"]


def test_dc_drive_removes_the_line(tmp_path):
    m, boot, _ = _mic(tmp_path, {"sync_pulse.buzzer_pin": 17, "sync_pulse.drive": "pwm"})
    _run(m)
    m.config.get.side_effect = lambda k, d=None: {"sync_pulse.buzzer_pin": 17,
                                                  "sync_pulse.drive": "dc"}.get(k, d)
    st = _run(m)
    assert boot.read_text() == BASE and not st["reboot_required"]


def test_hand_written_line_is_not_duplicated(tmp_path):
    m, boot, _ = _mic(tmp_path, {"sync_pulse.buzzer_pin": 17, "sync_pulse.drive": "pwm"})
    boot.write_text(BASE + "dtoverlay=pwm-pio,gpio=17\n")
    _run(m)
    assert boot.read_text().count("pwm-pio") == 1


def test_bad_pin_writes_nothing(tmp_path):
    m, boot, _ = _mic(tmp_path, {"sync_pulse.buzzer_pin": 40, "sync_pulse.drive": "pwm"})
    st = _run(m)
    assert boot.read_text() == BASE and st["boot_line"] is None


def test_not_root_writes_nothing(tmp_path):
    m, boot, _ = _mic(tmp_path, {"sync_pulse.buzzer_pin": 17, "sync_pulse.drive": "pwm"})
    with patch.object(mm.os, "geteuid", return_value=1000), \
         patch.object(mm, "find_pio_pwm", return_value=None):
        m._sync_buzzer_boot_config()
    assert boot.read_text() == BASE
