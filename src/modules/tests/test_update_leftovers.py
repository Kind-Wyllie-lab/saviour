"""Leftover update work dirs (saviour_update_*) are swept at module start."""
import os
import time

from src.modules.module import clean_stale_update_dirs


def _mk(parent, name, age_s, now):
    p = parent / name
    p.mkdir()
    (p / "saviour_update.zip").write_bytes(b"x" * 10)
    os.utime(p, (now - age_s, now - age_s))
    return p


def test_removes_only_old_update_dirs(tmp_path):
    now = time.time()
    old = _mk(tmp_path, "saviour_update_abc", 3600, now)
    fresh = _mk(tmp_path, "saviour_update_new", 30, now)     # an update in progress
    other = _mk(tmp_path, "something_else", 3600, now)
    removed = clean_stale_update_dirs(str(tmp_path), stale_s=600, now=now)
    assert removed == [str(old)]
    assert not old.exists() and fresh.exists() and other.exists()


def test_missing_parent_is_fine(tmp_path):
    assert clean_stale_update_dirs(str(tmp_path / "nope")) == []


def test_leaves_symlinks_alone(tmp_path):
    now = time.time()
    target = tmp_path / "keep"
    target.mkdir()
    link = tmp_path / "saviour_update_link"
    link.symlink_to(target)
    os.utime(link, (now - 3600, now - 3600), follow_symlinks=False)
    assert clean_stale_update_dirs(str(tmp_path), stale_s=600, now=now) == []
    assert target.exists()
