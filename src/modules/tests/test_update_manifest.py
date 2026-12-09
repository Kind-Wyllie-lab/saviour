"""Module update: files dropped from the package are removed, nothing else."""

from src.modules.update_manifest import (
    MANIFEST_NAME,
    package_files,
    remove_dropped_files,
)


def _touch(root, rel, text="x"):
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)
    return p


def test_package_files_skips_env_and_git(tmp_path):
    for rel in ("a.py", "src/b.py", "env/lib/c.py", ".git/HEAD", "sub/env/d.py"):
        _touch(tmp_path, rel)
    assert package_files(tmp_path) == {"a.py", "src/b.py", "sub/env/d.py"}


def test_first_update_deletes_nothing(tmp_path):
    _touch(tmp_path, "local_state.json")
    _touch(tmp_path, "src/a.py")
    assert remove_dropped_files(tmp_path, {"src/a.py"}) == []
    assert (tmp_path / "local_state.json").exists()
    assert (tmp_path / MANIFEST_NAME).read_text().splitlines() == ["src/a.py"]


def test_dropped_file_removed_and_empty_dir_pruned(tmp_path):
    _touch(tmp_path, "src/a.py")
    _touch(tmp_path, "src/sounds/8k.wav")
    _touch(tmp_path, ".env")
    remove_dropped_files(tmp_path, {"src/a.py", "src/sounds/8k.wav"})
    removed = remove_dropped_files(tmp_path, {"src/a.py"})
    assert removed == ["src/sounds/8k.wav"]
    assert not (tmp_path / "src/sounds").exists()
    assert (tmp_path / "src/a.py").exists()
    assert (tmp_path / ".env").exists()


def test_unsafe_manifest_entries_ignored(tmp_path):
    outside = _touch(tmp_path, "outside.txt")
    root = tmp_path / "install"
    root.mkdir()
    _touch(root, "env/keep.py")
    (root / MANIFEST_NAME).write_text("../outside.txt\nenv/keep.py\n/etc/passwd\n")
    assert remove_dropped_files(root, set()) == []
    assert outside.exists()
    assert (root / "env/keep.py").exists()
