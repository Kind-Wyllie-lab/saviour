import json

from src.shared import libcamera_log as ll


def _cfg(tmp_path, value):
    p = tmp_path / "active_config.json"
    p.write_text(json.dumps({"camera": {"libcamera_log_levels": value}}))
    return str(p)


def test_sets_env_from_config(tmp_path, monkeypatch):
    monkeypatch.delenv(ll.ENV, raising=False)
    assert ll.apply_log_levels(_cfg(tmp_path, "RPiSync:DEBUG,*:INFO")) == "RPiSync:DEBUG,*:INFO"
    assert ll.os.environ[ll.ENV] == "RPiSync:DEBUG,*:INFO"


def test_existing_env_wins(tmp_path, monkeypatch):
    monkeypatch.setenv(ll.ENV, "*:ERROR")
    assert ll.apply_log_levels(_cfg(tmp_path, "RPiSync:DEBUG")) is None
    assert ll.os.environ[ll.ENV] == "*:ERROR"


def test_ignores_missing_or_odd_values(tmp_path, monkeypatch):
    monkeypatch.delenv(ll.ENV, raising=False)
    assert ll.apply_log_levels(str(tmp_path / "nope.json")) is None
    assert ll.apply_log_levels(_cfg(tmp_path, "")) is None
    assert ll.apply_log_levels(_cfg(tmp_path, "RPiSync:DEBUG; rm -rf /")) is None
    assert ll.ENV not in ll.os.environ


def test_instance_paths():
    assert ll.active_config_path(0) == "/etc/saviour/module/active_config.json"
    assert ll.active_config_path(1) == "/etc/saviour/module/c1/active_config.json"
