"""Remove files a module update dropped from the package.

`update_saviour` rsyncs the controller's package over the install dir without
`--delete`, because the install dir may hold local state the package doesn't
carry (`env/`, `.git/`, `.env`, ...). So a file removed from the repo used to
stay on every module. Instead, each update records the files it installed in
a manifest; the next update deletes only files that were in the previous
package and are not in the new one. Anything never installed by an update is
never touched, and the first update with this code deletes nothing.
"""

from __future__ import annotations

import os
from pathlib import Path

MANIFEST_NAME = ".saviour_package_files"
# Same top-level dirs update_saviour's rsync excludes: never installed, never
# deleted.
EXCLUDED_TOP = ("env", ".git")


def package_files(source: str | os.PathLike) -> set[str]:
    """Relative paths of the regular files under `source` that rsync installs."""
    root = Path(source)
    files: set[str] = set()
    for dirpath, dirnames, filenames in os.walk(root):
        if Path(dirpath) == root:
            dirnames[:] = [d for d in dirnames if d not in EXCLUDED_TOP]
        for name in filenames:
            p = Path(dirpath) / name
            if p.is_file() and not p.is_symlink():
                files.add(p.relative_to(root).as_posix())
    files.discard(MANIFEST_NAME)
    return files


def _safe_rel(rel: str) -> bool:
    parts = Path(rel).parts
    return (
        bool(parts)
        and not Path(rel).is_absolute()
        and ".." not in parts
        and parts[0] not in EXCLUDED_TOP
    )


def remove_dropped_files(install_dir: str | os.PathLike,
                         new_files: set[str]) -> list[str]:
    """Delete files listed in the old manifest but absent from `new_files`,
    prune directories left empty, then write `new_files` as the manifest.
    Returns the relative paths deleted."""
    root = Path(install_dir)
    manifest = root / MANIFEST_NAME
    try:
        old = set(manifest.read_text().splitlines())
    except OSError:
        old = set()
    removed: list[str] = []
    for rel in sorted(old - new_files):
        if not _safe_rel(rel):
            continue
        path = root / rel
        if path.is_file() and not path.is_symlink():
            path.unlink()
            removed.append(rel)
            parent = path.parent
            while parent != root:
                try:
                    parent.rmdir()  # only succeeds when empty
                except OSError:
                    break
                parent = parent.parent
    tmp = manifest.with_suffix(".tmp")
    tmp.write_text("\n".join(sorted(new_files)) + "\n")
    os.replace(tmp, manifest)
    return removed
