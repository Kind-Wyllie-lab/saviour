"""Which build of SAVIOUR a device runs (plans/module-version-sync.md).

``__version__`` is written one commit behind and often doesn't change on a
merge, so it can't say whether two devices run the same code. A *build* is
a hash of the files that matter to a module: everything under ``BUILD_DIRS``
and the ``BUILD_FILES`` at the top of the checkout, minus caches and the
web frontend (modules don't run it, so a frontend-only change doesn't
restart the fleet). Local clutter at the top of a checkout (scratch files,
test litter) isn't in those paths and so never changes the build.

The controller computes its build when it stages a package, and writes it
into the package as ``BUILD_FILE``; a module reports the ``BUILD_FILE`` of
the package it installed. Stdlib only.
"""

from __future__ import annotations

import hashlib
import json
import os

BUILD_FILE = ".saviour_build"
BUILD_DIRS = ("src", "scripts", "tools", "hailo_models")
BUILD_FILES = ("pyproject.toml", "setup.sh", "mend.sh", "install.sh",
               "saviour-config", "saviour-status", "switch_role.sh",
               "uninstall.sh")
_SKIP_DIRS = {"__pycache__", ".pytest_cache", "node_modules", "dist", ".git", "env"}
_SKIP_REL = ("src/controller/frontend",)
# Rewritten by the pre-commit hook on every commit (git describe), so a
# docs-only commit would otherwise put every module through an update.
_SKIP_FILES = {"src/__version__.py"}


def counts(rel: str) -> bool:
    """Whether the file at ``rel`` (relative to a checkout's root, ``/``
    separators) is part of the build: the same rule as ``_files``."""
    if rel in BUILD_FILES:
        return True
    parts = rel.split("/")
    if len(parts) < 2 or parts[0] not in BUILD_DIRS or rel in _SKIP_FILES:
        return False
    if rel.endswith((".pyc", ".pyo")):
        return False
    for i, d in enumerate(parts[:-1]):
        if d in _SKIP_DIRS or d.endswith(".egg-info") \
                or "/".join(parts[:i + 1]) in _SKIP_REL:
            return False
    return True


def package_installed(zip_path: str, root: str) -> bool:
    """Whether every build file in the package at ``zip_path`` is on disk
    under ``root`` with the same contents: the package has been installed
    there. Files the package doesn't have (left over from an older version)
    don't count against it. A package wrapped in one top folder (GitHub's
    and the release site's ZIPs) is read from inside it."""
    import zipfile
    with zipfile.ZipFile(zip_path) as z:
        names = [n for n in z.namelist() if not n.endswith("/")]
        tops = {n.split("/", 1)[0] for n in names}
        strip = (len(tops) == 1 and all("/" in n for n in names))
        seen = 0
        for n in names:
            rel = n.split("/", 1)[1] if strip else n
            if not counts(rel):
                continue
            p = os.path.join(root, rel)
            if not os.path.isfile(p):
                return False
            zh = hashlib.sha256()
            with z.open(n) as f:
                for block in iter(lambda: f.read(1 << 20), b""):
                    zh.update(block)
            fh = hashlib.sha256()
            with open(p, "rb") as f:
                for block in iter(lambda: f.read(1 << 20), b""):
                    fh.update(block)
            if zh.digest() != fh.digest():
                return False
            seen += 1
    return seen > 0


def _files(root: str):
    for name in BUILD_FILES:
        p = os.path.join(root, name)
        if os.path.isfile(p):
            yield name
    for top in BUILD_DIRS:
        base = os.path.join(root, top)
        for dirpath, dirnames, filenames in os.walk(base):
            rel_dir = os.path.relpath(dirpath, root).replace(os.sep, "/")
            dirnames[:] = [
                d for d in dirnames
                if d not in _SKIP_DIRS and not d.endswith(".egg-info")
                and f"{rel_dir}/{d}" not in _SKIP_REL]
            for f in filenames:
                if f.endswith((".pyc", ".pyo")):
                    continue
                p = os.path.join(dirpath, f)
                rel = f"{rel_dir}/{f}"
                if rel in _SKIP_FILES:
                    continue
                if os.path.isfile(p) and not os.path.islink(p):
                    yield rel


def compute(root: str) -> str:
    """The build hash of the checkout at ``root`` (16 hex characters)."""
    h = hashlib.sha256()
    for rel in sorted(_files(root)):
        fh = hashlib.sha256()
        with open(os.path.join(root, rel), "rb") as f:
            for block in iter(lambda: f.read(1 << 20), b""):
                fh.update(block)
        h.update(f"{rel}\0{fh.hexdigest()}\n".encode())
    return h.hexdigest()[:16]


def stamp(build: str, version: str, staged_at: str) -> str:
    """``BUILD_FILE`` contents for a staged package."""
    return json.dumps({"build": build, "version": version,
                       "staged_at": staged_at}) + "\n"


def read_installed(root: str) -> str:
    """The build a device installed from a package, or "" (never updated by
    a package that carried one)."""
    try:
        with open(os.path.join(root, BUILD_FILE)) as f:
            return str(json.load(f).get("build") or "")
    except (OSError, ValueError, AttributeError):
        return ""
