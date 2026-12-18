"""SHA-256 per recorded file: ledger at staging, SHA256SUMS on the share
(plans/recording-file-hashing.md, phase 1)."""

import hashlib
import json
import os
import subprocess
from unittest.mock import MagicMock, patch

import pytest

from src.modules.file_hashes import (
    HashLedger,
    StagingHasher,
    append_sums,
    parse_sums,
    sha256_file,
    sums_line,
)
from src.modules.tests.test_export import _make_export

FILE = "sessA-100744_camera_ab12_(0_20261006-101254).ts"
DATA = b"frame" * 5000


def _digest(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


# --------------------------------------------------------------------------- #
# Ledger and sums format
# --------------------------------------------------------------------------- #

def test_ledger_round_trip_in_sha256sum_format(tmp_path):
    led = HashLedger(str(tmp_path / "hashes"))
    assert led.get(FILE) is None
    led.put(FILE, _digest(DATA))
    assert led.get(FILE) == _digest(DATA)
    text = (tmp_path / "hashes" / f"{FILE}.sha256").read_text()
    assert text == f"{_digest(DATA)}  {FILE}\n"
    assert not list((tmp_path / "hashes").glob("*.tmp"))
    led.remove(FILE)
    led.remove(FILE)                      # twice is fine
    assert led.get(FILE) is None


def test_parse_sums_accepts_binary_marker_and_skips_junk():
    d = _digest(b"x")
    text = f"{d}  a.ts\n{d} *b.csv\nnot a line\n\n{'z' * 64}  c\n"
    assert parse_sums(text) == {"a.ts": d, "b.csv": d}


def test_append_sums_replaces_not_duplicates(tmp_path):
    d1, d2, d3 = _digest(b"1"), _digest(b"2"), _digest(b"3")
    append_sums(str(tmp_path), {"b": d1, "a": d2})
    append_sums(str(tmp_path), {"b": d3})          # a retried pass
    append_sums(str(tmp_path), {})                 # nothing exported
    assert (tmp_path / "SHA256SUMS").read_text() == sums_line(d2, "a") + sums_line(d3, "b")


@pytest.mark.skipif(subprocess.run(["which", "sha256sum"], capture_output=True)
                    .returncode != 0, reason="needs coreutils sha256sum")
def test_sums_file_checks_with_coreutils(tmp_path):
    (tmp_path / FILE).write_bytes(DATA)
    (tmp_path / "x.csv").write_bytes(b"a,b\n")
    append_sums(str(tmp_path), {FILE: sha256_file(str(tmp_path / FILE)),
                                "x.csv": sha256_file(str(tmp_path / "x.csv"))})
    r = subprocess.run(["sha256sum", "-c", "SHA256SUMS"], cwd=tmp_path,
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr


def test_hasher_fills_the_ledger_and_skips_gone_files(tmp_path):
    led = HashLedger(str(tmp_path / "hashes"))
    p = tmp_path / FILE
    p.write_bytes(DATA)
    h = StagingHasher(led)
    h.submit(str(p))
    h.submit(str(tmp_path / "exported_meanwhile.ts"))
    h.join(timeout=10)
    assert led.get(FILE) == _digest(DATA)
    assert led.get("exported_meanwhile.ts") is None


# --------------------------------------------------------------------------- #
# Through Export
# --------------------------------------------------------------------------- #

def _exp(tmp_path, **cfg):
    exp = _make_export(str(tmp_path))
    if cfg:
        base = exp.config.get.side_effect
        exp.config.get.side_effect = lambda k, d=None: cfg.get(k, base(k, d))
    exp.facade = MagicMock()
    exp.facade.get_module_name.return_value = "camera_ab12"
    exp.facade.get_recording_folder.return_value = exp.to_export_folder
    nas = tmp_path / "nas"
    nas.mkdir()
    return exp, nas


def _stage(exp, tmp_path, name=FILE, data=DATA):
    src = tmp_path / "pending_file"
    src.mkdir(exist_ok=True)
    p = src / name
    p.write_bytes(data)
    assert exp.stage_file_for_export(str(p))
    exp.hasher.join(timeout=10)


def _export(exp, nas):
    with patch.object(exp, "_setup_export", return_value=str(nas)), \
         patch.object(exp, "_update_samba_settings"):
        return exp.export_staged("sessA-100744")


def test_staging_hashes_and_export_writes_sums(tmp_path):
    exp, nas = _exp(tmp_path)
    _stage(exp, tmp_path)
    assert exp.hash_ledger.get(FILE) == _digest(DATA)

    assert _export(exp, nas) == {"sessA-100744": True}
    assert parse_sums((nas / "SHA256SUMS").read_text()) == {FILE: _digest(DATA)}
    assert sha256_file(str(nas / FILE)) == _digest(DATA)
    exp.logger.error.assert_not_called()


def test_file_without_a_staging_hash_is_hashed_at_export(tmp_path):
    exp, nas = _exp(tmp_path)
    (tmp_path / "to_export" / FILE).write_bytes(DATA)     # staged before hashing
    _export(exp, nas)
    assert parse_sums((nas / "SHA256SUMS").read_text()) == {FILE: _digest(DATA)}
    assert exp.hash_ledger.get(FILE) == _digest(DATA)    # kept (not deleted)
    assert any("hashed at export" in str(c) for c in exp.logger.info.call_args_list)


def test_file_changed_after_staging_is_reported_without_verify(tmp_path):
    exp, nas = _exp(tmp_path, **{"export.verify_readback": False})
    _stage(exp, tmp_path)
    (tmp_path / "to_export" / FILE).write_bytes(DATA + b"!")   # disk fault
    _export(exp, nas)
    exp.logger.error.assert_called()
    assert "changed on the local disk" in str(exp.logger.error.call_args)
    # The share's sums describe the copy it holds.
    assert parse_sums((nas / "SHA256SUMS").read_text()) == {FILE: _digest(DATA + b"!")}


def test_deleting_the_local_copy_drops_its_ledger_entry(tmp_path):
    exp, nas = _exp(tmp_path, **{"export.delete_on_export": True})
    _stage(exp, tmp_path)
    _export(exp, nas)
    assert os.listdir(exp.exported_folder) == []
    assert exp.hash_ledger.get(FILE) is None


def test_failed_copy_is_not_listed(tmp_path):
    exp, nas = _exp(tmp_path)
    _stage(exp, tmp_path)
    with patch("src.modules.export._copy_with_progress", side_effect=OSError(5, "EIO")):
        assert _export(exp, nas) == {"sessA-100744": False}
    assert not (nas / "SHA256SUMS").exists()
    assert exp.hash_ledger.get(FILE) == _digest(DATA)    # kept for the retry


def test_manifest_lists_the_digest(tmp_path):
    exp, nas = _exp(tmp_path, **{"export.manifest_enabled": True})
    _stage(exp, tmp_path)
    _export(exp, nas)
    manifest = next(nas.glob("export_manifest_*.txt")).read_text()
    assert f"SHA-256: {_digest(DATA)}" in manifest


def test_files_left_unhashed_are_queued_when_export_starts_up(tmp_path):
    from src.modules.export import Export
    (tmp_path / "to_export").mkdir()
    (tmp_path / "to_export" / FILE).write_bytes(DATA)
    (tmp_path / "to_export" / f"PENDING_{FILE}").write_bytes(DATA)
    cfg = MagicMock()
    cfg.get.side_effect = lambda k, d=None: {
        "recording.recording_folder": str(tmp_path)}.get(k, d)
    exp = Export.__new__(Export)                # no Samba set-up
    exp.config = cfg
    exp.logger = MagicMock()
    exp.to_export_folder = str(tmp_path / "to_export")
    exp._queue_unhashed()
    exp.hasher.join(timeout=10)
    assert exp.hash_ledger.get(FILE) == _digest(DATA)
    assert exp.hash_ledger.get(f"PENDING_{FILE}") is None


# --------------------------------------------------------------------------- #
# tools/verify_session.py
# --------------------------------------------------------------------------- #

def _session(tmp_path):
    root = tmp_path / "sessA-100744"
    mod = root / "20261006" / "camera_ab12"
    mod.mkdir(parents=True)
    for name, data in ((FILE, DATA), ("t.csv", b"a,b\n")):
        (mod / name).write_bytes(data)
    append_sums(str(mod), {FILE: _digest(DATA), "t.csv": _digest(b"a,b\n")})
    (root / "session_metadata.json").write_text("{}")   # controller's, root level
    return root, mod


def _verify(*args):
    from tools import verify_session
    return verify_session.main([str(a) for a in args])


def test_verify_good_session_passes(tmp_path, capsys):
    root, _ = _session(tmp_path)
    assert _verify(root) == 0
    assert "2 ok" in capsys.readouterr().out


@pytest.mark.parametrize("fault", ["flip", "missing", "unlisted"])
def test_verify_reports_each_fault(tmp_path, capsys, fault):
    root, mod = _session(tmp_path)
    if fault == "flip":
        b = bytearray(DATA)
        b[100] ^= 1
        (mod / FILE).write_bytes(bytes(b))
    elif fault == "missing":
        (mod / "t.csv").unlink()
    else:
        (mod / "extra.flac").write_bytes(b"x")
    rc = _verify(root)
    out = capsys.readouterr().out
    expect = {"flip": "MISMATCH", "missing": "MISSING", "unlisted": "UNLISTED"}[fault]
    assert f"{expect}: " in out
    assert rc == (0 if fault == "unlisted" else 1)
    if fault == "unlisted":
        assert _verify(root, "--strict") == 1


def test_verify_flags_folders_without_sums(tmp_path, capsys):
    root, _ = _session(tmp_path)
    old = root / "20261006" / "microphone_4703"
    old.mkdir()
    (old / "a.flac").write_bytes(b"x")
    assert _verify(root) == 0
    assert "microphone_4703: no SHA256SUMS" in capsys.readouterr().out
    assert _verify(root, "--strict") == 1


# --------------------------------------------------------------------------- #
# Phase 2: verify before delete
# --------------------------------------------------------------------------- #

def _faults(exp):
    exp.on_integrity_fault = MagicMock()
    return exp.on_integrity_fault


def test_share_copy_is_read_back_before_the_local_copy_goes(tmp_path):
    exp, nas = _exp(tmp_path, **{"export.delete_on_export": True})
    _stage(exp, tmp_path)
    with patch("src.modules.export._hash_throttled",
               wraps=__import__("src.modules.export", fromlist=["x"])._hash_throttled
               ) as rb:
        assert _export(exp, nas) == {"sessA-100744": True}
    rb.assert_called_once()
    assert rb.call_args.args[0].endswith(f"PENDING_{FILE}")   # before the rename
    assert sha256_file(str(nas / FILE)) == _digest(DATA)
    assert os.listdir(exp.to_export_folder) == []
    assert any("share copy verified 1" in str(c)
               for c in exp.logger.info.call_args_list)


def test_readback_mismatch_keeps_the_local_copy_and_removes_the_share_copy(tmp_path):
    exp, nas = _exp(tmp_path, **{"export.delete_on_export": True})
    faults = _faults(exp)
    _stage(exp, tmp_path)
    with patch("src.modules.export._hash_throttled", return_value="0" * 64):
        assert _export(exp, nas) == {"sessA-100744": False}
    assert sorted(os.listdir(nas)) == []                      # no copy, no sums
    assert os.listdir(exp.to_export_folder) == [FILE]         # kept for the retry
    assert exp.hash_ledger.get(FILE) == _digest(DATA)
    faults.assert_not_called()                                # once is not a fault

    # The retry, with the share fixed, goes through.
    assert _export(exp, nas) == {"sessA-100744": True}
    assert parse_sums((nas / "SHA256SUMS").read_text()) == {FILE: _digest(DATA)}
    assert exp.readback_failures == {}


def test_repeated_readback_mismatch_raises_one_fault(tmp_path):
    exp, nas = _exp(tmp_path, **{"export.verify_max_retries": 3})
    faults = _faults(exp)
    _stage(exp, tmp_path)
    with patch("src.modules.export._hash_throttled", return_value="0" * 64):
        for _ in range(5):
            _export(exp, nas)
    faults.assert_called_once()
    f = faults.call_args.args[0]
    assert f["kind"] == "readback_mismatch" and f["attempts"] == 3
    assert f["filename"] == FILE and f["session"] == "sessA-100744"
    assert os.listdir(exp.to_export_folder) == [FILE]         # still retrying


def test_file_changed_after_staging_is_quarantined(tmp_path):
    exp, nas = _exp(tmp_path, **{"export.delete_on_export": True})
    faults = _faults(exp)
    _stage(exp, tmp_path)
    (tmp_path / "to_export" / FILE).write_bytes(DATA + b"!")   # disk fault
    assert _export(exp, nas) == {"sessA-100744": False}
    assert os.listdir(nas) == ["QUARANTINED.json"]            # nothing exported
    assert os.listdir(exp.to_export_folder) == []
    assert os.listdir(exp.quarantine_folder) == [FILE]
    q = json.loads((nas / "QUARANTINED.json").read_text())[FILE]
    assert q["staged_sha256"] == _digest(DATA) and q["reason"] == "source_changed"
    assert q["now_sha256"] == _digest(DATA + b"!") and q["module"] == "camera_ab12"
    assert q["held_in"] == os.path.join(exp.quarantine_folder, FILE)
    assert exp.hash_ledger.get(FILE) == _digest(DATA)         # the staging hash
    f = faults.call_args.args[0]
    assert f["kind"] == "source_changed" and f["filename"] == FILE
    # The next pass has nothing left to retry.
    assert _export(exp, nas) == {"sessA-100744": True}


def test_verify_fails_on_a_quarantined_file(tmp_path, capsys):
    root, mod = _session(tmp_path)
    from src.modules.file_hashes import add_quarantined
    add_quarantined(str(mod), "seg2.mp4", {
        "staged_sha256": "a" * 64, "now_sha256": "b" * 64, "reason": "source_changed",
        "held_in": "/var/lib/saviour/recordings/quarantine/seg2.mp4",
        "module": "camera_ab12"})
    assert _verify(root) == 1
    out = capsys.readouterr().out
    assert "2 ok, 1 quarantined" in out
    assert "QUARANTINED: seg2.mp4: source_changed, not on the share" in out
    assert "camera_ab12:/var/lib/saviour/recordings/quarantine/seg2.mp4" in out


def test_verify_sees_a_folder_where_everything_was_quarantined(tmp_path, capsys):
    exp, nas = _exp(tmp_path)
    _stage(exp, tmp_path)
    (tmp_path / "to_export" / FILE).write_bytes(DATA + b"!")
    _export(exp, nas)
    assert _verify(nas) == 1
    assert f"QUARANTINED: {FILE}" in capsys.readouterr().out


def test_verify_drops_a_quarantine_entry_once_a_good_copy_is_listed(tmp_path, capsys):
    root, mod = _session(tmp_path)
    from src.modules.file_hashes import add_quarantined
    add_quarantined(str(mod), FILE, {"reason": "source_changed"})
    assert _verify(root) == 0


def test_readback_throttle_paces_the_read(tmp_path):
    from src.modules import export as export_mod
    p = tmp_path / "f"
    p.write_bytes(b"x" * (2 * 1024 * 1024))
    with patch.object(export_mod.time, "sleep") as sleep:
        assert export_mod._hash_throttled(str(p), 8) == _digest(b"x" * 2 * 1024 * 1024)
    # 2 MiB at 1 MB/s: about 2 s of sleeping in all.
    assert 1.5 < sum(c.args[0] for c in sleep.call_args_list) < 2.2
    with patch.object(export_mod.time, "sleep") as sleep:
        export_mod._hash_throttled(str(p), 0)
    sleep.assert_not_called()
