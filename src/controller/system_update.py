#!/usr/bin/env python3
"""
Controller self-update primitives.

`git fetch` + hard-reset the controller's checkout to `origin/<current
branch>`, stage the result as the module update package, and optionally
(a) rebuild + restart the controller onto the new code and/or (b) tell every
module to pull the package.

Standalone (no Flask / no `web` import) so it can be driven from either
`web.py`'s Socket.IO `git_pull_update` handler or the REST endpoint
`POST /api/v1/system/update` without those importing each other. web.py
currently keeps its own older closure-based copy of this flow; new callers
should use this module and web.py can be migrated onto it later.

The flow deliberately only ever pulls the checkout's own already-configured
`origin`/branch -- never a caller-supplied URL or ref -- so it adds no new
untrusted-input path (contrast `update_saviour`'s caller-supplied
`controller_url`). A hard reset (not a merge) is used because a device that
has ever taken a ZIP update has a working tree git never checked out, which
a merge would spuriously conflict against.
"""

import json
import logging
import os
import subprocess
import zipfile
from datetime import UTC, datetime

from src.shared import build_id, timestamps
from src.shared.dep_check import missing_dependencies

try:
    import pwd  # POSIX only; the controller is Linux, dev/CI may not be
except ImportError:  # pragma: no cover
    pwd = None

_LOG = logging.getLogger(__name__)


def _tree_owner(path: str) -> str | None:
    """Login name that owns *path*, or None if it can't be resolved."""
    if pwd is None:
        return None
    try:
        return pwd.getpwuid(os.stat(path).st_uid).pw_name
    except (OSError, KeyError):
        return None


def _current_user() -> str | None:
    if pwd is None:
        return None
    try:
        return pwd.getpwuid(os.geteuid()).pw_name
    except (KeyError, AttributeError):
        return None


def _as_owner(src_root: str, argv: list[str]) -> list[str]:
    """Prefix *argv* with `sudo -n -u <owner>` when the checkout is owned by
    a different user than the one running (the service runs as root but the
    tree — and the SSH key that can pull it — belongs to `pi`). No-op when we
    already are the owner or can't tell. `sudo -n` fails fast, never prompts."""
    owner = _tree_owner(src_root)
    if owner and owner != _current_user():
        return ["sudo", "-n", "-u", owner, *argv]
    return argv


def _reclaim_tree(path: str, owner: str | None) -> int:
    """Give *owner* back every file under *path* it doesn't own (only when
    running as root, else a no-op). Undoes earlier root builds, whose
    root-owned dist/ and node_modules/ broke the owner's own `npm run build`
    with EACCES. Doesn't follow symlinks. Returns how many entries changed."""
    if pwd is None or not owner or not os.path.exists(path) or os.geteuid() != 0:
        return 0
    try:
        ent = pwd.getpwnam(owner)
    except KeyError:
        return 0
    uid, gid = ent.pw_uid, ent.pw_gid
    changed = 0
    paths = [path]
    for root, dirs, files in os.walk(path):
        paths.extend(os.path.join(root, n) for n in dirs + files)
    for p in paths:
        try:
            if os.lstat(p).st_uid != uid:
                os.lchown(p, uid, gid)
                changed += 1
        except OSError:
            pass
    return changed


def _npm_as_owner(src_root: str, npm: str, npm_env: dict,
                  args: list[str]) -> list[str]:
    """argv running `npm *args` as the checkout's owner when that isn't us,
    so build output belongs to the user who edits and builds the tree.
    sudo resets the environment, so PATH (nvm's node) and HOME (npm's cache)
    go through `env`."""
    owner = _tree_owner(src_root)
    if pwd is None or not owner or owner == _current_user():
        return [npm, *args]
    try:
        home = pwd.getpwnam(owner).pw_dir
    except KeyError:
        return [npm, *args]
    return ["sudo", "-n", "-u", owner, "env", f"PATH={npm_env.get('PATH', '')}",
            f"HOME={home}", npm, *args]


SRC_ROOT = "/usr/local/src/saviour"
UPDATE_STORE = "/var/lib/saviour/updates"
UPDATE_ZIP = os.path.join(UPDATE_STORE, "saviour-latest.zip")
UPDATE_META = os.path.join(UPDATE_STORE, "update_meta.json")


def version_from_filename(filename: str) -> str | None:
    """The release version a package's filename names, as ``v<x.y[.z]>``:
    ``saviour-v0.13.zip`` (ours) and ``saviour-0.13.zip`` (GitHub's "Source
    code (zip)" for tag v0.13, which drops the ``v``). None when the name
    carries no version (``saviour-main.zip``, ``backup.zip``)."""
    import re
    stem = os.path.splitext(os.path.basename(filename or ""))[0]
    m = re.search(r"(?:^|[-_])v?(\d+\.\d+(?:\.\d+)*(?:-[\w.]+)?)$", stem)
    return f"v{m.group(1)}" if m else None


def package_version(data: bytes) -> str | None:
    """The version in a package's ``src/__version__.py`` (top folder or
    not), else None."""
    import io
    import re
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            for name in z.namelist():
                if name == "src/__version__.py" or name.endswith("/src/__version__.py"):
                    m = re.search(r'__version__\s*=\s*["\']([^"\']+)["\']',
                                  z.read(name).decode(errors="replace"))
                    return m.group(1) if m else None
    except zipfile.BadZipFile:
        return None
    return None


def check_release_package(data: bytes, expected_sha256: str, tag: str) -> str | None:
    """Why a downloaded release package must not be staged, or None if it's
    the release it claims to be: the SHA-256 published with it, and its own
    version file naming the tag (plans/rig-updates.md)."""
    import hashlib
    got = hashlib.sha256(data).hexdigest()
    if got != (expected_sha256 or "").strip().lower():
        return (f"The download doesn't match the published release "
                f"(SHA-256 {got[:12]}…, expected {(expected_sha256 or '?')[:12]}…). "
                "Try again.")
    version = package_version(data)
    if version != tag:
        return f"The package says it is {version or 'no version'}, not {tag}."
    return None
# Dirs never shipped in the module package.
STAGE_SKIP_DIRS = {".git", "env", "__pycache__", ".pytest_cache", "dist",
                   ".eggs", "node_modules"}

# Same location + layout web.py's revert-from-UI (revert_controller_update)
# reads, so a snapshot taken here is revertible from the web UI unchanged.
CTRL_BACKUP_DIR = "/var/lib/saviour/controller_backups"
CTRL_BACKUP_KEEP = 3
CTRL_BACKUP_EXCLUDES = ["env/", ".git/", "node_modules/", "__pycache__/",
                        ".pytest_cache/", ".eggs/"]


def snapshot(reason: str, version: str = "unknown",
             src_root: str = SRC_ROOT, backup_dir: str = CTRL_BACKUP_DIR) -> dict:
    """rsync `src_root` into a fresh timestamped dir under `backup_dir` before
    an update overwrites it (`--link-dest` against the newest existing so
    keeping several is cheap). Best-effort: logs and returns
    `{"ok": False, ...}` on failure rather than aborting the update. Mirrors
    web.py's `_snapshot_controller`."""
    import shutil
    ts = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    name = f"{ts}_{version}"
    dest = os.path.join(backup_dir, name)
    os.makedirs(backup_dir, exist_ok=True)
    existing = sorted(
        (d for d in os.listdir(backup_dir)
         if os.path.isdir(os.path.join(backup_dir, d))), reverse=True)
    cmd = ["rsync", "-a", "--delete"]
    cmd += [f"--exclude={e}" for e in CTRL_BACKUP_EXCLUDES]
    if existing:
        cmd.append("--link-dest=" + os.path.join(backup_dir, existing[0]) + "/")
    cmd += [f"{src_root}/", f"{dest}/"]
    try:
        subprocess.run(cmd, check=True, capture_output=True, text=True, timeout=600)
        meta = {"version": version,
                "created_at": datetime.now(UTC).isoformat(), "reason": reason}
        with open(os.path.join(dest, ".backup_meta.json"), "w") as f:
            json.dump(meta, f, indent=2)
        for old in existing[CTRL_BACKUP_KEEP - 1:]:
            shutil.rmtree(os.path.join(backup_dir, old), ignore_errors=True)
        _LOG.info("snapshot: saved %s (%s)", name, reason)
        return {"ok": True, "name": name, **meta}
    except Exception as e:                                  # noqa: BLE001
        _LOG.error("snapshot failed (%s): %s", reason, e)
        shutil.rmtree(dest, ignore_errors=True)
        return {"ok": False, "error": str(e)}


def git_checkout_info(src_root: str = SRC_ROOT) -> dict:
    """`{"available": True, "branch": ..., "remote": ...}` when `src_root` is a
    git checkout on a named branch with an `origin` remote, else
    `{"available": False, "reason": ...}`."""
    if not os.path.isdir(os.path.join(src_root, ".git")):
        return {"available": False, "reason": "No git checkout on this device"}
    try:
        branch = subprocess.run(
            _as_owner(src_root, ["git", "-C", src_root, "rev-parse",
                                 "--abbrev-ref", "HEAD"]),
            capture_output=True, text=True, timeout=10, check=False,
        ).stdout.strip()
        if not branch or branch == "HEAD":
            return {"available": False,
                    "reason": "Detached HEAD -- checkout a branch first"}
        remote = subprocess.run(
            _as_owner(src_root, ["git", "-C", src_root, "remote",
                                 "get-url", "origin"]),
            capture_output=True, text=True, timeout=10, check=False,
        ).stdout.strip()
        if not remote:
            return {"available": False, "reason": "No 'origin' remote configured"}
        return {"available": True, "branch": branch, "remote": remote}
    except Exception as e:                                  # noqa: BLE001
        return {"available": False, "reason": str(e)}


def origin_reachable(src_root: str = SRC_ROOT, timeout: float = 10) -> dict:
    """Whether `origin` answers right now: `{"reachable": bool, "reason"?}`.

    `git ls-remote` rather than a generic internet probe, since it exercises
    exactly what a pull needs (DNS, route, and the SSH key / credentials the
    remote takes); offline rigs fail it fast. BatchMode + ConnectTimeout so SSH
    never prompts or hangs; the subprocess timeout bounds everything else."""
    try:
        r = subprocess.run(
            _as_owner(src_root, [
                "git", "-C", src_root,
                "-c", "core.sshCommand=ssh -o BatchMode=yes -o ConnectTimeout=5",
                "ls-remote", "--exit-code", "origin", "HEAD"]),
            capture_output=True, text=True, timeout=timeout, check=False,
        )
    except subprocess.TimeoutExpired:
        return {"reachable": False, "reason": "Timed out reaching origin"}
    except Exception as e:                                  # noqa: BLE001
        return {"reachable": False, "reason": str(e)}
    if r.returncode == 0:
        return {"reachable": True}
    err = (r.stderr or "").strip().splitlines()
    return {"reachable": False,
            "reason": err[-1] if err else "Could not reach origin"}


def fetch(branch: str, src_root: str = SRC_ROOT) -> None:
    """`git fetch --prune origin <branch>`; raises `CalledProcessError`."""
    subprocess.run(
        _as_owner(src_root, ["git", "-C", src_root, "fetch", "--prune",
                             "origin", branch]),
        check=True, capture_output=True, text=True, timeout=120)


def reset_to_origin(branch: str, src_root: str = SRC_ROOT) -> str:
    """`git reset --hard origin/<branch>`; raises `CalledProcessError`.
    Returns the new short HEAD."""
    subprocess.run(
        _as_owner(src_root, ["git", "-C", src_root, "reset", "--hard",
                             f"origin/{branch}"]),
        check=True, capture_output=True, text=True, timeout=30)
    return _short_head(src_root)


def pull_and_reset(branch: str, src_root: str = SRC_ROOT) -> dict:
    """`fetch` then `reset_to_origin`. Raises `subprocess.CalledProcessError`
    on git failure. Returns `{"branch", "old_commit", "new_commit"}`."""
    old = _short_head(src_root)
    fetch(branch, src_root)
    new = reset_to_origin(branch, src_root)
    _LOG.info("system_update: %s %s -> %s", branch, old, new)
    return {"branch": branch, "old_commit": old, "new_commit": new}


def _short_head(src_root: str) -> str:
    return subprocess.run(
        _as_owner(src_root, ["git", "-C", src_root, "rev-parse",
                             "--short", "HEAD"]),
        capture_output=True, text=True, timeout=10, check=False,
    ).stdout.strip()


def _file_sha256(path: str) -> str:
    import hashlib
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def stage_zip(version: str = "unknown", src_root: str = SRC_ROOT,
              zip_path: str = UPDATE_ZIP, meta_path: str = UPDATE_META) -> dict:
    """Zip `src_root`'s working tree to `zip_path` (atomic via `.tmp` +
    `os.replace`) and write `meta_path`. This is what `GET /update/package`
    serves to modules."""
    os.makedirs(os.path.dirname(zip_path), exist_ok=True)
    tmp = zip_path + ".tmp"
    skipped = 0
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as zf:
        for dirpath, dirnames, filenames in os.walk(src_root):
            # Any virtualenv (env-nwb, env-val, ...), not only env/: they
            # tripled the package and got installed on every module.
            dirnames[:] = [d for d in dirnames
                           if d not in STAGE_SKIP_DIRS
                           and not d.endswith(".egg-info")
                           and not os.path.isfile(
                               os.path.join(dirpath, d, "pyvenv.cfg"))]
            for filename in filenames:
                if filename.endswith(".pyc") or (
                        filename == build_id.BUILD_FILE and dirpath == src_root):
                    continue
                abs_path = os.path.join(dirpath, filename)
                # Regular files only: opening a FIFO blocks forever (lgpio
                # leaves .lgd-nfy* pipes in the TTL variant's directory).
                if not os.path.isfile(abs_path):
                    continue
                rel_path = os.path.relpath(abs_path, src_root)
                try:
                    zf.write(abs_path, rel_path)
                except Exception as fe:                     # noqa: BLE001
                    _LOG.warning("stage_zip: skipping %s: %s", rel_path, fe)
                    skipped += 1
        # Which build this is (plans/module-version-sync.md): modules
        # report it back once installed, so the controller can tell who is
        # behind. Not the version: that is a commit behind.
        build = build_id.compute(src_root)
        staged_at = timestamps.iso()
        zf.writestr(build_id.BUILD_FILE, build_id.stamp(build, version, staged_at))
    size = os.path.getsize(tmp)
    os.replace(tmp, zip_path)
    meta = {
        "version": version,
        "filename": f"saviour-{version}.zip",
        "size_bytes": size,
        "uploaded_at": staged_at,
        "build": build,
        "package_sha256": _file_sha256(zip_path),
    }
    with open(meta_path, "w") as f:
        json.dump(meta, f, indent=2)
    _LOG.info("stage_zip: staged %s (%d KiB, %d skipped)",
              version, size // 1024, skipped)
    return meta


def notify_modules(send_command, module_ids, controller_url: str) -> int:
    """Send `update_saviour` to each module id. `send_command` is
    `facade.send_command(module_id, command, params)`. Best-effort per module;
    returns the count attempted."""
    for mid in module_ids:
        try:
            send_command(mid, "update_saviour",
                         {"controller_url": controller_url})
        except Exception as e:                              # noqa: BLE001
            _LOG.error("notify_modules: %s failed: %s", mid, e)
    return len(list(module_ids))


def find_npm() -> tuple[str | None, dict]:
    """(npm path, env to run it with). Falls back to the newest nvm install
    under /home/pi/.nvm, where the controller's node lives. npm's shebang is
    `#!/usr/bin/env node`, and saviour.service's PATH doesn't include nvm's
    bin dir, so running that npm by absolute path fails with
    "env: 'node': No such file or directory". The env returned puts npm's
    own bin dir first on PATH."""
    import glob
    import shutil
    npm = shutil.which("npm")
    if not npm:
        cands = sorted(glob.glob("/home/pi/.nvm/versions/node/*/bin/npm"))
        npm = cands[-1] if cands else None
    env = dict(os.environ)
    if npm:
        env["PATH"] = os.path.dirname(npm) + os.pathsep + env.get("PATH", "")
    return npm, env


REVERT_RESTART_UNIT = "saviour-revert-restart"


def regenerate_service_and_restart() -> None:
    """Rewrite saviour.service (`saviour-config --regenerate-service`) and
    restart it, from a transient systemd unit of its own. The regenerate
    stops saviour.service first (configure_service), so run from inside the
    service it killed its caller before anything could start it again (the
    controller stayed down after a Revert, found 2026-12-18); the transient
    unit outlives the stop. Whichever saviour-config is on disk runs (after
    a Revert, the restored version's), so this can't rely on it not
    stopping the service."""
    subprocess.Popen([
        "sudo", "systemd-run", f"--unit={REVERT_RESTART_UNIT}", "--collect",
        "--quiet", "/bin/sh", "-c",
        "saviour-config --regenerate-service; systemctl restart saviour.service",
    ])


def build_and_restart(src_root: str = SRC_ROOT, rebuild_frontend: bool = True,
                      emit=None) -> None:
    """`pip install --no-index` + (optional) `npm install && npm run build` +
    `systemctl restart saviour.service`. Blocking except the final restart
    (spawned detached) -- run this on a worker thread; the restart kills the
    caller. `emit(event, payload)`, when given, receives the Socket.IO progress
    events the web UI shows (`deploy_update_status` / `deploy_update_error`).
    The npm build also gives modules time to fetch /update/package before the
    controller drops, when this runs as part of an "update everything"."""
    import time

    try:
        try:
            missing = missing_dependencies(src_root)
        except Exception as e:
            _LOG.warning("build_and_restart: dependency check failed: %s", e)
            missing = []
        if missing:
            _LOG.warning("build_and_restart: missing Python packages (install "
                         "with internet access): %s", ", ".join(missing))
        if rebuild_frontend:
            frontend_dir = os.path.join(src_root, "src/controller/frontend")
            npm, npm_env = find_npm()
            if npm and os.path.isdir(frontend_dir):
                if emit:
                    emit("deploy_update_status", {"stage": "building_frontend"})
                _LOG.info("build_and_restart: rebuilding frontend")
                # npm runs as the checkout's owner, not the service's root:
                # root-built files in dist/ and node_modules/ made the owner's
                # next `npm run build` fail with EACCES. Earlier root builds'
                # files are handed back first.
                owner = _tree_owner(src_root)
                for sub in ("dist", "node_modules", ".env.local"):
                    n = _reclaim_tree(os.path.join(frontend_dir, sub), owner)
                    if n:
                        _LOG.info("build_and_restart: %s: %d entries back to %s",
                                  sub, n, owner)
                subprocess.run(
                    _npm_as_owner(src_root, npm, npm_env, ["install", "--silent"]),
                    cwd=frontend_dir, capture_output=True, env=npm_env)
                b = subprocess.run(
                    _npm_as_owner(src_root, npm, npm_env, ["run", "build"]),
                    cwd=frontend_dir, capture_output=True, text=True, env=npm_env)
                if b.returncode != 0:
                    _LOG.warning("build_and_restart: frontend build failed: %s",
                                 b.stderr)
            else:
                _LOG.warning("build_and_restart: npm not found -- frontend not rebuilt")
        else:
            _LOG.info("build_and_restart: skipping frontend rebuild")
    except Exception as e:                                  # noqa: BLE001
        _LOG.error("build_and_restart: build step failed: %s", e)
        if emit:
            emit("deploy_update_error", {"error": str(e)})
        return
    _LOG.info("build_and_restart: restarting saviour.service")
    time.sleep(2)
    subprocess.Popen(["sudo", "systemctl", "restart", "saviour.service"])
