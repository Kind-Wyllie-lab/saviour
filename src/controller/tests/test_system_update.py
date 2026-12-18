"""Tests for src/controller/system_update.py.

git_checkout_info / pull_and_reset / notify_modules exercised with
subprocess mocked; stage_zip runs for real against a temp tree.
"""

import json
import os
import subprocess
import zipfile
from unittest.mock import MagicMock, patch

import pytest

from src.controller import system_update as su

# --------------------------------------------------------------------------- #
# _as_owner
# --------------------------------------------------------------------------- #

class TestAsOwner:
    def test_noop_when_owner_is_self(self):
        with patch.object(su, "_tree_owner", return_value="me"), \
             patch.object(su, "_current_user", return_value="me"):
            assert su._as_owner("/x", ["git", "status"]) == ["git", "status"]

    def test_wraps_in_sudo_when_owner_differs(self):
        with patch.object(su, "_tree_owner", return_value="pi"), \
             patch.object(su, "_current_user", return_value="root"):
            assert su._as_owner("/x", ["git", "fetch"]) == [
                "sudo", "-n", "-u", "pi", "git", "fetch"]

    def test_noop_when_owner_unresolvable(self):
        with patch.object(su, "_tree_owner", return_value=None):
            assert su._as_owner("/x", ["git", "x"]) == ["git", "x"]


# --------------------------------------------------------------------------- #
# git_checkout_info
# --------------------------------------------------------------------------- #

class TestGitCheckoutInfo:
    def test_no_git_dir(self, tmp_path):
        info = su.git_checkout_info(str(tmp_path))
        assert info == {"available": False,
                        "reason": "No git checkout on this device"}

    def test_named_branch_with_origin(self, tmp_path):
        (tmp_path / ".git").mkdir()
        outs = {"rev-parse": "staging\n", "get-url": "git@github.com:x/y.git\n"}

        def fake_run(cmd, **kw):
            key = "rev-parse" if "rev-parse" in cmd else "get-url"
            return MagicMock(stdout=outs[key])

        with patch.object(su.subprocess, "run", side_effect=fake_run):
            info = su.git_checkout_info(str(tmp_path))
        assert info == {"available": True, "branch": "staging",
                        "remote": "git@github.com:x/y.git"}

    def test_detached_head(self, tmp_path):
        (tmp_path / ".git").mkdir()
        with patch.object(su.subprocess, "run",
                          return_value=MagicMock(stdout="HEAD\n")):
            info = su.git_checkout_info(str(tmp_path))
        assert info["available"] is False
        assert "Detached HEAD" in info["reason"]

    def test_no_origin_remote(self, tmp_path):
        (tmp_path / ".git").mkdir()

        def fake_run(cmd, **kw):
            return MagicMock(stdout="main\n" if "rev-parse" in cmd else "\n")

        with patch.object(su.subprocess, "run", side_effect=fake_run):
            info = su.git_checkout_info(str(tmp_path))
        assert info["available"] is False
        assert "origin" in info["reason"]


class TestOriginReachable:
    def test_reachable(self):
        with patch.object(su.subprocess, "run",
                          return_value=MagicMock(returncode=0, stderr="")) as run:
            assert su.origin_reachable("/x") == {"reachable": True}
        cmd = run.call_args.args[0]
        assert "ls-remote" in cmd and "origin" in cmd

    def test_unreachable_reports_last_stderr_line(self):
        err = "ssh: Could not resolve hostname github.com\nfatal: Could not read"
        with patch.object(su.subprocess, "run",
                          return_value=MagicMock(returncode=128, stderr=err)):
            assert su.origin_reachable("/x") == {
                "reachable": False, "reason": "fatal: Could not read"}

    def test_timeout(self):
        with patch.object(su.subprocess, "run",
                          side_effect=subprocess.TimeoutExpired("git", 10)):
            info = su.origin_reachable("/x")
        assert info["reachable"] is False
        assert "Timed out" in info["reason"]


# --------------------------------------------------------------------------- #
# pull_and_reset
# --------------------------------------------------------------------------- #

class TestPullAndReset:
    def test_runs_fetch_then_reset_and_reports_commits(self):
        calls = []
        heads = iter(["aaaaaaa", "bbbbbbb"])

        def fake_run(cmd, **kw):
            calls.append(cmd)
            if "rev-parse" in cmd:
                return MagicMock(stdout=next(heads) + "\n")
            return MagicMock(stdout="", stderr="")

        with patch.object(su.subprocess, "run", side_effect=fake_run):
            res = su.pull_and_reset("staging", src_root="/x")

        assert res == {"branch": "staging",
                       "old_commit": "aaaaaaa", "new_commit": "bbbbbbb"}
        assert ["git", "-C", "/x", "fetch", "--prune", "origin", "staging"] in calls
        assert ["git", "-C", "/x", "reset", "--hard", "origin/staging"] in calls

    def test_git_failure_propagates(self):
        def fake_run(cmd, **kw):
            if "rev-parse" in cmd:
                return MagicMock(stdout="aaa\n")
            raise subprocess.CalledProcessError(1, cmd, stderr="boom")

        with patch.object(su.subprocess, "run", side_effect=fake_run):
            with pytest.raises(subprocess.CalledProcessError):
                su.pull_and_reset("staging", src_root="/x")


# --------------------------------------------------------------------------- #
# stage_zip  (real)
# --------------------------------------------------------------------------- #

class TestStageZip:
    def test_zips_tree_skipping_junk_and_writes_meta(self, tmp_path):
        src = tmp_path / "src"
        (src / "src" / "controller").mkdir(parents=True)
        (src / "src" / "controller" / "web.py").write_text("x = 1\n")
        (src / "README.md").write_text("hi\n")
        (src / ".git").mkdir()
        (src / ".git" / "HEAD").write_text("ref: x\n")
        (src / "env").mkdir()
        (src / "env" / "big").write_text("y" * 100)
        (src / "src" / "controller" / "cache.pyc").write_text("nope")

        zp = tmp_path / "store" / "pkg.zip"
        mp = tmp_path / "store" / "meta.json"
        meta = su.stage_zip(version="v9.9-1-gdead", src_root=str(src),
                            zip_path=str(zp), meta_path=str(mp))

        assert zp.exists() and not (tmp_path / "store" / "pkg.zip.tmp").exists()
        names = set(zipfile.ZipFile(zp).namelist())
        assert "src/controller/web.py" in names
        assert "README.md" in names
        assert not any(n.startswith(".git/") for n in names)
        assert not any(n.startswith("env/") for n in names)
        assert not any(n.endswith(".pyc") for n in names)
        assert meta["version"] == "v9.9-1-gdead"
        assert json.loads(mp.read_text())["size_bytes"] == os.path.getsize(zp)

    def test_stamps_the_build_into_the_package_and_meta(self, tmp_path):
        import hashlib

        from src.shared import build_id
        src = tmp_path / "src"
        (src / "src").mkdir(parents=True)
        (src / "src" / "a.py").write_text("x\n")
        (src / build_id.BUILD_FILE).write_text('{"build": "old"}')  # not re-shipped
        zp = tmp_path / "pkg.zip"
        meta = su.stage_zip(version="v1", src_root=str(src), zip_path=str(zp),
                            meta_path=str(tmp_path / "m.json"))
        assert meta["build"] == build_id.compute(str(src))
        assert meta["package_sha256"] == hashlib.sha256(zp.read_bytes()).hexdigest()
        z = zipfile.ZipFile(zp)
        assert z.namelist().count(build_id.BUILD_FILE) == 1
        assert json.loads(z.read(build_id.BUILD_FILE))["build"] == meta["build"]

    def test_skips_every_virtualenv_not_only_env(self, tmp_path):
        # env-nwb / env-val on the controller tripled the package (327 MB
        # unpacked) and were installed on every module.
        src = tmp_path / "src"
        (src / "src").mkdir(parents=True)
        (src / "src" / "a.py").write_text("x\n")
        for venv in ("env-nwb", "env-val", "tools/scratch/venv"):
            (src / venv / "lib").mkdir(parents=True)
            (src / venv / "pyvenv.cfg").write_text("home = /usr/bin\n")
            (src / venv / "lib" / "big.so").write_text("y" * 100)
        (src / "env-notes").mkdir()            # not a venv: kept
        (src / "env-notes" / "n.txt").write_text("keep\n")

        zp = tmp_path / "pkg.zip"
        su.stage_zip(src_root=str(src), zip_path=str(zp),
                     meta_path=str(tmp_path / "m.json"))
        names = set(zipfile.ZipFile(zp).namelist())
        assert names == {"src/a.py", "env-notes/n.txt", ".saviour_build"}

    @pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs POSIX FIFOs")
    def test_skips_fifos_instead_of_blocking_on_them(self, tmp_path):
        """2026-10-02: lgpio's .lgd-nfy0 pipe in variants/ttl/ made
        zf.write() block forever, hanging POST /api/v1/system/update."""
        import threading

        src = tmp_path / "src"
        ttl = src / "src" / "modules" / "variants" / "ttl"
        ttl.mkdir(parents=True)
        (ttl / "ttl_module.py").write_text("x = 1\n")
        os.mkfifo(ttl / ".lgd-nfy0")
        zp = tmp_path / "store" / "pkg.zip"

        t = threading.Thread(target=su.stage_zip, daemon=True, kwargs=dict(
            src_root=str(src), zip_path=str(zp),
            meta_path=str(tmp_path / "store" / "meta.json")))
        t.start()
        t.join(timeout=10)
        assert not t.is_alive(), "stage_zip blocked on the FIFO"
        names = set(zipfile.ZipFile(zp).namelist())
        assert "src/modules/variants/ttl/ttl_module.py" in names
        assert not any(n.endswith(".lgd-nfy0") for n in names)


# --------------------------------------------------------------------------- #
# notify_modules
# --------------------------------------------------------------------------- #

class TestNotifyModules:
    def test_sends_update_saviour_to_each(self):
        send = MagicMock()
        n = su.notify_modules(send, ["cam_a", "cam_b"], "http://10.0.0.1:5000")
        assert n == 2
        send.assert_any_call("cam_a", "update_saviour",
                             {"controller_url": "http://10.0.0.1:5000"})
        send.assert_any_call("cam_b", "update_saviour",
                             {"controller_url": "http://10.0.0.1:5000"})

    def test_one_failure_does_not_stop_the_rest(self):
        send = MagicMock(side_effect=[RuntimeError("x"), None])
        n = su.notify_modules(send, ["a", "b"], "http://c:5000")
        assert n == 2
        assert send.call_count == 2


# --------------------------------------------------------------------------- #
# snapshot
# --------------------------------------------------------------------------- #

class TestSnapshot:
    def test_success_writes_meta_and_prunes(self, tmp_path):
        bdir = tmp_path / "backups"
        bdir.mkdir()
        for old in ("20200101T000000Z_v1", "20200102T000000Z_v2",
                    "20200103T000000Z_v3"):
            (bdir / old).mkdir()

        def fake_run(cmd, **kw):
            # emulate rsync creating dest
            dest = cmd[-1].rstrip("/")
            os.makedirs(dest, exist_ok=True)
            return MagicMock(returncode=0)

        with patch.object(su.subprocess, "run", side_effect=fake_run):
            res = su.snapshot("pre-x", "v4", src_root=str(tmp_path),
                              backup_dir=str(bdir))
        assert res["ok"] is True
        snap = bdir / res["name"]
        assert json.loads((snap / ".backup_meta.json").read_text())["reason"] == "pre-x"
        # kept CTRL_BACKUP_KEEP-1 of the pre-existing + the new one
        remaining = sorted(p.name for p in bdir.iterdir())
        assert res["name"] in remaining
        assert len(remaining) <= su.CTRL_BACKUP_KEEP

    def test_rsync_failure_is_best_effort(self, tmp_path):
        with patch.object(su.subprocess, "run",
                          side_effect=subprocess.CalledProcessError(1, "rsync")):
            res = su.snapshot("pre-x", "v4", src_root=str(tmp_path),
                              backup_dir=str(tmp_path / "b"))
        assert res["ok"] is False
        assert "error" in res


# ---------------------------------------------------------------------------
# find_npm: nvm's npm needs node on PATH (desk soak 2026-09-30)
# ---------------------------------------------------------------------------

def test_find_npm_puts_nvm_bin_dir_first_on_path(monkeypatch):
    from src.controller import system_update
    fake = "/home/pi/.nvm/versions/node/v22.22.2/bin/npm"
    monkeypatch.setattr("shutil.which", lambda _name: None)
    monkeypatch.setattr("glob.glob", lambda _pat: [
        "/home/pi/.nvm/versions/node/v20.1.0/bin/npm", fake])
    monkeypatch.setenv("PATH", "/usr/bin")
    npm, env = system_update.find_npm()
    assert npm == fake
    assert env["PATH"].split(os.pathsep)[0] == os.path.dirname(fake)
    assert env["PATH"].endswith("/usr/bin")


def test_find_npm_none_when_absent(monkeypatch):
    from src.controller import system_update
    monkeypatch.setattr("shutil.which", lambda _name: None)
    monkeypatch.setattr("glob.glob", lambda _pat: [])
    npm, _env = system_update.find_npm()
    assert npm is None


# --------------------------------------------------------------------------- #
# Frontend build runs as the checkout owner (root-owned dist/ fix)
# --------------------------------------------------------------------------- #

class TestNpmAsOwner:
    def test_plain_npm_when_we_own_the_tree(self):
        with patch.object(su, "_tree_owner", return_value="pi"), \
             patch.object(su, "_current_user", return_value="pi"):
            assert su._npm_as_owner("/x", "/n/npm", {"PATH": "/n"},
                                    ["run", "build"]) == ["/n/npm", "run", "build"]

    def test_sudo_to_owner_carrying_path_and_home(self):
        ent = MagicMock(pw_dir="/home/pi")
        with patch.object(su, "_tree_owner", return_value="pi"), \
             patch.object(su, "_current_user", return_value="root"), \
             patch.object(su.pwd, "getpwnam", return_value=ent):
            assert su._npm_as_owner("/x", "/n/npm", {"PATH": "/n:/usr/bin"},
                                    ["install"]) == [
                "sudo", "-n", "-u", "pi", "env", "PATH=/n:/usr/bin",
                "HOME=/home/pi", "/n/npm", "install"]

    def test_plain_npm_when_owner_unknown(self):
        with patch.object(su, "_tree_owner", return_value=None):
            assert su._npm_as_owner("/x", "npm", {}, ["install"]) == ["npm", "install"]


class TestReclaimTree:
    def test_noop_when_not_root(self, tmp_path):
        with patch.object(su.os, "geteuid", return_value=1000):
            assert su._reclaim_tree(str(tmp_path), "pi") == 0

    def test_chowns_only_foreign_entries(self, tmp_path):
        (tmp_path / "a").mkdir()
        (tmp_path / "a" / "f.js").write_text("x")
        (tmp_path / "g.js").write_text("y")
        me = os.getuid()
        ent = MagicMock(pw_uid=me + 1, pw_gid=me + 1)
        owned = {str(tmp_path / "g.js")}  # already the owner's
        real_lstat = os.lstat

        def fake_lstat(p):
            st = real_lstat(p)
            fields = list(st[:10])
            fields[4] = me + 1 if str(p) in owned else st.st_uid  # st_uid
            return os.stat_result(fields)

        with patch.object(su.os, "geteuid", return_value=0), \
             patch.object(su.pwd, "getpwnam", return_value=ent), \
             patch.object(su.os, "lstat", side_effect=fake_lstat), \
             patch.object(su.os, "lchown") as lchown:
            assert su._reclaim_tree(str(tmp_path), "pi") == 3
        done = {c.args[0] for c in lchown.call_args_list}
        assert done == {str(tmp_path), str(tmp_path / "a"), str(tmp_path / "a" / "f.js")}

    def test_missing_path_is_fine(self, tmp_path):
        with patch.object(su.os, "geteuid", return_value=0):
            assert su._reclaim_tree(str(tmp_path / "nope"), "pi") == 0


def _release_zip(version: str, top: str = "saviour-v0.13/") -> bytes:
    import io
    import zipfile as zf
    buf = io.BytesIO()
    with zf.ZipFile(buf, "w") as z:
        z.writestr(f"{top}src/__version__.py", f'__version__ = "{version}"\n')
        z.writestr(f"{top}README", "hi")
    return buf.getvalue()


def test_package_version_reads_the_version_file():
    from src.controller import system_update as su
    assert su.package_version(_release_zip("v0.13")) == "v0.13"
    assert su.package_version(_release_zip("v0.13", top="")) == "v0.13"
    assert su.package_version(b"not a zip") is None


def test_check_release_package():
    import hashlib

    from src.controller import system_update as su
    data = _release_zip("v0.13")
    sha = hashlib.sha256(data).hexdigest()
    assert su.check_release_package(data, sha, "v0.13") is None
    assert su.check_release_package(data, sha.upper(), "v0.13") is None
    assert "SHA-256" in su.check_release_package(data[:-1] + b"x", sha, "v0.13")
    assert "not v0.14" in su.check_release_package(data, sha, "v0.14")
    other = _release_zip("v0.12-3-gabc")
    assert "v0.12-3-gabc" in su.check_release_package(
        other, hashlib.sha256(other).hexdigest(), "v0.13")



class TestVersionFromFilename:
    """Hand-uploaded packages: the version their filename names."""

    def test_our_names_and_githubs(self):
        from src.controller.system_update import version_from_filename as v
        assert v("saviour-v0.13.zip") == "v0.13"
        assert v("saviour-0.13.zip") == "v0.13"          # GitHub source zip
        assert v("saviour-v0.13.1.zip") == "v0.13.1"
        assert v("/tmp/x/saviour-0.14-rc1.zip") == "v0.14-rc1"

    def test_no_version_in_name(self):
        from src.controller.system_update import version_from_filename as v
        assert v("saviour-main.zip") is None
        assert v("backup.zip") is None
        assert v("") is None


def test_revert_restart_runs_outside_the_service():
    # saviour-config --regenerate-service stops saviour.service; run from
    # inside it, it killed its caller before the restart (2026-12-18).
    with patch.object(su.subprocess, "Popen") as popen:
        su.regenerate_service_and_restart()
    argv = popen.call_args.args[0]
    assert argv[:3] == ["sudo", "systemd-run", f"--unit={su.REVERT_RESTART_UNIT}"]
    script = argv[-1]
    assert script.index("--regenerate-service") < script.index("systemctl restart saviour")
