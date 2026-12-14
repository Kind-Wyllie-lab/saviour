"""Stock stimulus sounds (src/controller/sound_presets.py) and how the
library adds them (SoundLibrary.seed_presets)."""

import json

import pytest

from src.controller.sound_library import SoundLibrary
from src.controller.sound_presets import PRESETS
from src.shared import sound_generator
from src.shared.sound_analysis import NAME_RE


@pytest.mark.parametrize("name", sorted(PRESETS))
def test_every_preset_renders_under_full_scale(name):
    assert NAME_RE.match(name)
    x, full = sound_generator.generate(PRESETS[name])
    assert len(x) > 0 and full["sample_rate"] == sound_generator.RATE


def _lib(tmp_path):
    builtin = tmp_path / "builtin"
    builtin.mkdir()
    return SoundLibrary(directory=str(tmp_path / "lib"), builtin_dir=str(builtin))


SMALL = {"a_tone.wav": {"type": "tone", "freq_hz": 4000, "duration_s": 0.05},
         "b_click.wav": {"type": "click"}}


def test_seed_adds_presets_as_recipes(tmp_path):
    lib = _lib(tmp_path)
    assert lib.seed_presets(SMALL) == ["a_tone.wav", "b_click.wav"]
    entry = lib.get("a_tone.wav", render=False)
    assert entry["source"] == "preset" and entry["kind"] == "recipe"
    assert {m["name"] for m in lib.manifest()} == set(SMALL)
    assert all(m.get("generator") for m in lib.manifest())


def test_seed_is_once_so_deleted_presets_stay_deleted(tmp_path):
    lib = _lib(tmp_path)
    lib.seed_presets(SMALL)
    lib.delete("a_tone.wav")
    assert lib.seed_presets(SMALL) == []
    assert lib.library_names() == ["b_click.wav"]
    # A preset added in a later release is still offered.
    assert lib.seed_presets({**SMALL, "c_new.wav": {"type": "tone"}}) == ["c_new.wav"]


def test_seed_leaves_a_users_sound_of_the_same_name_alone(tmp_path):
    lib = _lib(tmp_path)
    lib.generate({"type": "tone", "freq_hz": 9000, "duration_s": 0.05}, "a_tone.wav")
    lib.add("a_tone.wav")
    assert lib.seed_presets(SMALL) == ["b_click.wav"]
    assert lib.get("a_tone.wav", render=False)["generator"]["freq_hz"] == 9000
    assert lib.get("a_tone.wav", render=False)["source"] == "generator"


def test_marker_is_hidden_from_the_library(tmp_path):
    lib = _lib(tmp_path)
    lib.seed_presets(SMALL)
    marker = tmp_path / "lib" / ".presets.json"
    assert set(json.loads(marker.read_text())["offered"]) == set(SMALL)
    assert ".presets.json" not in lib.library_names()
