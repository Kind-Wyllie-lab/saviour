"""Build the GitHub Pages site rigs update from (plans/rig-updates.md).

Run by ``.github/workflows/release-site.yml`` on every release tag (and on
``main``): for the newest ``keep`` release tags merged into ``origin/main``
it writes

    releases/<tag>/saviour-<tag>.zip.part000, .part001, …
    releases/<tag>/release.json     {tag, date, commit, sha256, size, parts, …}
    releases/latest.json            the newest release's release.json
    releases/index.json             {"releases": [release.json, …]} newest first

The package is the tag's tree (``git archive``, top folder
``saviour-<tag>/``, the layout of a GitHub source ZIP, which the controller's
upload already takes) with ``src/__version__.py`` set to the tag. It is cut
into parts because a web page fetches it (Pages allows that; GitHub's own
downloads don't) and a ~90 MB single file is near what Pages serves well.

    python -m src.controller.release_site --out site [--keep 3] [--part-mb 40]

Stdlib only; ``git`` on PATH.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import subprocess
import zipfile

from src.shared import versions

VERSION_FILE = "src/__version__.py"
SCHEMA = 1


def _git(repo: str, *args: str, binary: bool = False):
    out = subprocess.run(["git", "-C", repo, *args], check=True,
                         capture_output=True)
    return out.stdout if binary else out.stdout.decode().strip()


def release_tags(repo: str, ref: str = "origin/main") -> list[str]:
    """Release tags (``vX.Y[.Z]``) merged into ``ref``, newest first."""
    tags = [t for t in _git(repo, "tag", "--merged", ref).split() if
            versions.is_release_tag(t)]
    return sorted(tags, key=lambda t: _sort_key(t), reverse=True)


def _sort_key(tag: str):
    v = versions.parse(tag)
    return v.numbers + (0,) * (6 - len(v.numbers))


def set_version(zip_bytes: bytes, tag: str) -> bytes:
    """``zip_bytes`` with every ``*/src/__version__.py`` rewritten as ``tag``
    (git archive gives the tree's own one, which is a commit behind)."""
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zin, \
            zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zout:
        found = False
        for info in zin.infolist():
            data = zin.read(info)
            if info.filename.endswith("/" + VERSION_FILE) or info.filename == VERSION_FILE:
                data = f'__version__ = "{tag}"\n'.encode()
                found = True
            zout.writestr(info, data)
        if not found:
            raise ValueError(f"{VERSION_FILE} not in the package for {tag}")
    return out.getvalue()


def package(repo: str, tag: str) -> bytes:
    raw = _git(repo, "archive", "--format=zip", f"--prefix=saviour-{tag}/",
               tag, binary=True)
    return set_version(raw, tag)


def split(data: bytes, part_bytes: int) -> list[bytes]:
    return [data[i:i + part_bytes] for i in range(0, len(data), part_bytes)] or [b""]


def write_release(repo: str, tag: str, out_dir: str, part_bytes: int) -> dict:
    data = package(repo, tag)
    rel_dir = os.path.join(out_dir, "releases", tag)
    os.makedirs(rel_dir, exist_ok=True)
    name = f"saviour-{tag}.zip"
    parts = []
    for i, chunk in enumerate(split(data, part_bytes)):
        pname = f"{name}.part{i:03d}"
        with open(os.path.join(rel_dir, pname), "wb") as f:
            f.write(chunk)
        parts.append({"file": pname, "size": len(chunk),
                      "sha256": hashlib.sha256(chunk).hexdigest()})
    meta = {
        "schema": SCHEMA,
        "tag": tag,
        "commit": _git(repo, "rev-list", "-n", "1", tag),
        "date": _git(repo, "log", "-1", "--format=%cI", tag),
        "filename": name,
        "size": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
        "base": f"releases/{tag}/",
        "parts": parts,
    }
    with open(os.path.join(rel_dir, "release.json"), "w") as f:
        json.dump(meta, f, indent=1)
    return meta


def build(repo: str, out_dir: str, keep: int = 3, part_mb: float = 40,
          ref: str = "origin/main", repo_url: str = "") -> list[dict]:
    tags = release_tags(repo, ref)[:keep]
    if not tags:
        raise SystemExit(f"No release tags merged into {ref}")
    part_bytes = int(part_mb * 1024 * 1024)
    metas = []
    for tag in tags:
        meta = write_release(repo, tag, out_dir, part_bytes)
        if repo_url:
            meta["notes_url"] = f"{repo_url}/releases/tag/{tag}"
        metas.append(meta)
    rel = os.path.join(out_dir, "releases")
    with open(os.path.join(rel, "latest.json"), "w") as f:
        json.dump(metas[0], f, indent=1)
    with open(os.path.join(rel, "index.json"), "w") as f:
        json.dump({"schema": SCHEMA, "releases": metas}, f, indent=1)
    with open(os.path.join(out_dir, "index.html"), "w") as f:
        f.write("<!doctype html><meta charset=utf-8><title>SAVIOUR releases</title>"
                "<h1>SAVIOUR releases</h1><p>Rigs update from here through their web "
                "UI (the Update button on the System page). Newest first:</p><ul>"
                + "".join(f"<li>{m['tag']} ({m['date'][:10]}, {m['size'] // 1048576} MB)"
                          "</li>" for m in metas) + "</ul>")
    return metas


def main(argv=None) -> None:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--repo", default=".")
    p.add_argument("--out", required=True)
    p.add_argument("--keep", type=int, default=3)
    p.add_argument("--part-mb", type=float, default=40)
    p.add_argument("--ref", default="origin/main")
    p.add_argument("--repo-url", default="")
    a = p.parse_args(argv)
    for m in build(a.repo, a.out, a.keep, a.part_mb, a.ref, a.repo_url):
        print(f"{m['tag']}: {m['size']} bytes in {len(m['parts'])} part(s), "
              f"sha256 {m['sha256'][:12]}…")


if __name__ == "__main__":
    main()
