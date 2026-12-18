import hashlib
import io
import json
import os
import subprocess
import zipfile

import pytest

from src.controller import release_site as rs


def _git(repo, *args):
    subprocess.run(["git", "-C", repo, "-c", "user.name=t", "-c", "user.email=t@t",
                    *args], check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path):
    r = str(tmp_path / "repo")
    os.makedirs(os.path.join(r, "src"))
    _git(r, "init", "-q", "-b", "main")

    def commit(msg, version):
        with open(os.path.join(r, "src", "__version__.py"), "w") as f:
            f.write(f'__version__ = "{version}"\n')
        with open(os.path.join(r, "README"), "a") as f:
            f.write(msg + "\n" + "x" * 5000 + "\n")
        _git(r, "add", "-A")
        _git(r, "commit", "-q", "-m", msg)

    commit("one", "v0.8-3-gaaaa")
    _git(r, "tag", "v0.9")
    commit("two", "v0.9-1-gbbbb")
    _git(r, "tag", "v0.10")
    _git(r, "checkout", "-q", "-b", "staging")
    commit("three", "v0.10-1-gcccc")
    _git(r, "tag", "v0.11")          # not merged into main: never published
    _git(r, "tag", "v0.12-rc")       # not a release tag
    _git(r, "checkout", "-q", "main")
    return r


def test_release_tags_on_main_only_newest_first(repo):
    assert rs.release_tags(repo, "main") == ["v0.10", "v0.9"]


def test_build_writes_parts_manifests_and_the_tag_as_version(repo, tmp_path):
    out = str(tmp_path / "site")
    metas = rs.build(repo, out, keep=3, part_mb=0.0002, ref="main",
                     repo_url="https://github.com/o/r")
    assert [m["tag"] for m in metas] == ["v0.10", "v0.9"]
    latest = json.load(open(os.path.join(out, "releases", "latest.json")))
    assert latest["tag"] == "v0.10" and latest["notes_url"].endswith("/tag/v0.10")
    index = json.load(open(os.path.join(out, "releases", "index.json")))
    assert [m["tag"] for m in index["releases"]] == ["v0.10", "v0.9"]

    base = os.path.join(out, latest["base"])
    assert len(latest["parts"]) > 1
    data = b"".join(open(os.path.join(base, p["file"]), "rb").read()
                    for p in latest["parts"])
    assert len(data) == latest["size"]
    assert hashlib.sha256(data).hexdigest() == latest["sha256"]
    for p in latest["parts"]:
        part = open(os.path.join(base, p["file"]), "rb").read()
        assert hashlib.sha256(part).hexdigest() == p["sha256"]
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        assert z.read("saviour-v0.10/src/__version__.py").decode().strip() \
            == '__version__ = "v0.10"'
        assert "saviour-v0.10/README" in z.namelist()


def test_keep_limits_the_releases(repo, tmp_path):
    metas = rs.build(repo, str(tmp_path / "s"), keep=1, ref="main")
    assert [m["tag"] for m in metas] == ["v0.10"]
    assert not os.path.exists(tmp_path / "s" / "releases" / "v0.9")


def test_set_version_needs_the_version_file():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("saviour-v1/README", "hi")
    with pytest.raises(ValueError):
        rs.set_version(buf.getvalue(), "v1")
