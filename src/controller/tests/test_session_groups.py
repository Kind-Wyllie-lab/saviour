"""tools/session_by_group.py: files a session by module.group (habitat box)
as hard links + index.csv, leaving the original tree untouched."""

import csv
import json
import os

from src.controller import session_groups as sbg

SESSION = "hab_trial-all-090000Z"
DAY = "20261215"


def _module(root, folder, group, files):
    d = root / DAY / folder
    d.mkdir(parents=True)
    module = {"name": folder}
    if group is not None:
        module["group"] = group
    (d / "config.json").write_text(json.dumps({"module": module}))
    for name in files:
        (d / name).write_text(name)
    return d


def _session(tmp_path):
    root = tmp_path / SESSION
    seg = "(0_20261215-090001)"
    _module(root, "B01_top", "B01",
            [f"{SESSION}_B01_top_{seg}.ts", f"{SESSION}_B01_top_{seg}_timestamps.csv"])
    _module(root, "B01_side", "B01", [f"{SESSION}_B01_side_{seg}.ts"])
    _module(root, "B02_top", "B02", [f"{SESSION}_B02_top_{seg}.ts"])
    # one mic module, AudioMoths labelled by box; one label isn't a box
    _module(root, "A", "mics", [
        f"{SESSION}_A_4703_B01_{seg}.flac", f"{SESSION}_A_4703_B01_{seg}_timestamps.txt",
        f"{SESSION}_A_4703_B02_{seg}.flac", f"{SESSION}_A_4703_X9_{seg}.flac",
        f"{SESSION}_A_4703_health_metadata_{seg}.csv"])
    _module(root, "old_cam", None, [f"{SESSION}_old_cam_{seg}.ts"])
    (root / "session_metadata.json").write_text("{}")
    return root


def _index(out):
    with open(out / "index.csv") as f:
        return list(csv.DictReader(f))


def test_files_by_group_as_hard_links(tmp_path):
    root = _session(tmp_path)
    res = sbg.build(str(root))
    out = root / "by_group"

    # B01: 2 cameras (3 + 2 files incl. config.json) + its AudioMoth (2)
    assert res["groups"] == {"B01": 7, "B02": 3, "_ungrouped": 2, "mics": 3}
    link = out / "B01" / DAY / "B01_top" / f"{SESSION}_B01_top_(0_20261215-090001).ts"
    orig = root / DAY / "B01_top" / link.name
    assert os.stat(link).st_ino == os.stat(orig).st_ino      # no copy
    assert orig.exists()                                      # untouched


def test_audio_follows_its_audiomoth_label(tmp_path):
    root = _session(tmp_path)
    sbg.build(str(root))
    rows = {r["file"]: r["group"] for r in _index(root / "by_group")}
    assert rows[f"{SESSION}_A_4703_B01_(0_20261215-090001).flac"] == "B01"
    assert rows[f"{SESSION}_A_4703_B01_(0_20261215-090001)_timestamps.txt"] == "B01"
    assert rows[f"{SESSION}_A_4703_B02_(0_20261215-090001).flac"] == "B02"
    # a label that isn't a box, and the module's own files: module's group
    assert rows[f"{SESSION}_A_4703_X9_(0_20261215-090001).flac"] == "mics"
    assert rows[f"{SESSION}_A_4703_health_metadata_(0_20261215-090001).csv"] == "mics"


def test_index_columns_and_segment_time(tmp_path):
    root = _session(tmp_path)
    sbg.build(str(root))
    row = next(r for r in _index(root / "by_group") if r["file"].endswith("B02_top_(0_20261215-090001).ts"))
    assert row == {"group": "B02", "date": DAY, "module": "B02_top",
                   "file": row["file"], "kind": "video", "segment": "0",
                   "segment_start_utc": "2026-12-15T09:00:01+00:00",
                   "bytes": str(len(row["file"]))}


def test_rerun_rebuilds_with_changed_groups(tmp_path):
    root = _session(tmp_path)
    sbg.build(str(root))
    cfg = root / DAY / "B02_top" / "config.json"
    cfg.write_text(json.dumps({"module": {"group": "B03"}}))
    res = sbg.build(str(root))
    # no camera is in B02 any more, so B02's AudioMoth falls back to the
    # microphone module's group
    assert "B02" not in res["groups"] and res["groups"]["B03"] == 2
    assert res["groups"]["mics"] == 4
    assert not (root / "by_group" / "B02" / DAY / "B02_top").exists()
    assert (root / "by_group" / "B03" / DAY / "B02_top").is_dir()


def test_index_only_makes_no_links(tmp_path):
    root = _session(tmp_path)
    res = sbg.build(str(root), index_only=True)
    assert res["linked"] == 0
    assert sorted(os.listdir(root / "by_group")) == ["index.csv"]


def test_group_names_are_made_safe():
    assert sbg.safe_group("Box 1/left") == "Box_1_left"
    assert sbg.safe_group("  ") == "_ungrouped"
    assert sbg.safe_group("../x") == "x"


def test_summary_lists_groups_and_when_filed(tmp_path):
    root = _session(tmp_path)
    s = sbg.summary(str(root))
    assert s["built_at"] is None
    assert s["groups"]["B01"]["modules"] == ["A", "B01_side", "B01_top"]
    assert s["groups"]["B01"]["files"] == 7
    assert s["groups"]["_ungrouped"]["modules"] == ["old_cam"]
    sbg.build(str(root))
    assert sbg.summary(str(root))["built_at"] is not None
