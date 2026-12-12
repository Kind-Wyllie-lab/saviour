"""Validation S3: licences of every dependency, against SAVIOUR's MIT licence.

  python3 -m tools.validation.licence_audit [--out DIR]

Python: pyproject.toml's runtime dependencies and everything they require,
as installed in the running environment (run it with the deployed env,
env/bin/python; the OS's own Python packages are left out), from metadata
(License-Expression, License, then trove classifiers). Frontend: every
package under src/controller/frontend/node_modules that the production
build can reach (dependencies, recursively; devDependencies listed apart,
since they don't ship). Bundled assets (firmware, models, sounds, fonts) are
listed by path for a manual check: they carry no machine-readable licence.

Each licence is classed permissive / weak-copyleft / strong-copyleft /
unknown. MIT code can use permissive and weak-copyleft (LGPL, MPL) libraries
as separate components; strong copyleft (GPL, AGPL) in something that ships
or links needs a decision.
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import re
from importlib import metadata

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
FRONTEND = os.path.join(ROOT, "src", "controller", "frontend")

PERMISSIVE = re.compile(r"(?i)\b(MIT|BSD|Apache|ISC|PSF|Python Software|HPND|Zlib|Unlicense|"
                        r"CC0|0BSD|BlueOak|Public Domain|WTFPL|X11|Expat|UPL|CC-BY-4|"
                        r"Python-2\.0|Historical Permission)\b")
WEAK = re.compile(r"(?i)(LGPL|Lesser General|\bMPL|Mozilla Public|\bEPL|Eclipse|CDDL|"
                  r"\bZPL|Zope Public)")
STRONG = re.compile(r"(?i)(AGPL|\bGPL|GNU GPL|General Public License|Affero|SSPL|CC-BY-NC|"
                    r"CC-BY-SA)")


def classify(lic: str) -> str:
    if not lic or lic.strip().upper() in ("UNKNOWN", "NONE", ""):
        return "unknown"
    # "MIT OR GPL" style: the permissive choice is available.
    if re.search(r"(?i)\bOR\b", lic) and PERMISSIVE.search(lic):
        return "permissive"
    if WEAK.search(lic):
        return "weak-copyleft"
    if STRONG.search(lic):
        return "strong-copyleft"
    if PERMISSIVE.search(lic):
        return "permissive"
    return "unknown"


def _req_names(reqs) -> list[str]:
    out = []
    for r in reqs or []:
        if ";" in r and "extra ==" in r.split(";", 1)[1]:
            continue                      # optional extras don't install
        m = re.match(r"\s*([A-Za-z0-9_.\-]+)", r)
        if m:
            out.append(m.group(1))
    return out


def project_requirements() -> list[str]:
    """Runtime dependencies named in pyproject.toml (not the optional extras)."""
    import tomllib
    with open(os.path.join(ROOT, "pyproject.toml"), "rb") as f:
        return _req_names(tomllib.load(f)["project"].get("dependencies"))


def dependency_closure(roots: list[str]) -> set[str]:
    """roots plus everything they require, recursively, as installed."""
    norm = lambda n: re.sub(r"[-_.]+", "-", n).lower()  # noqa: E731
    seen, stack = set(), list(roots)
    while stack:
        n = norm(stack.pop())
        if n in seen:
            continue
        seen.add(n)
        try:
            stack += _req_names(metadata.requires(n))
        except metadata.PackageNotFoundError:
            continue
    return seen


def python_licences(only: set[str] | None = None) -> list[dict]:
    out = []
    for d in metadata.distributions():
        if only is not None and re.sub(r"[-_.]+", "-", d.metadata.get("Name") or "").lower() not in only:
            continue
        md = d.metadata
        name = md.get("Name") or "?"
        lic = (md.get("License-Expression") or "").strip()
        if not lic:
            raw = (md.get("License") or "").strip()
            lic = raw.splitlines()[0][:80] if raw and len(raw) < 200 else ""
            if not lic or lic.upper() == "UNKNOWN":
                cls = [c.split("::")[-1].strip() for c in md.get_all("Classifier") or []
                       if c.startswith("License ::")]
                lic = "; ".join(cls) or lic or ("(full text)" if raw else "")
        out.append({"name": name, "version": md.get("Version"), "licence": lic,
                    "class": classify(lic)})
    return sorted({o["name"].lower(): o for o in out}.values(), key=lambda o: o["name"].lower())


def _pkg_json(name: str) -> dict | None:
    p = os.path.join(FRONTEND, "node_modules", name, "package.json")
    try:
        with open(p) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _lic_of(pj: dict) -> str:
    lic = pj.get("license") or pj.get("licenses") or ""
    if isinstance(lic, dict):
        lic = lic.get("type", "")
    if isinstance(lic, list):
        lic = " OR ".join((x.get("type", "") if isinstance(x, dict) else str(x)) for x in lic)
    return str(lic)


def npm_licences() -> tuple[list[dict], list[dict]]:
    with open(os.path.join(FRONTEND, "package.json")) as f:
        root = json.load(f)
    shipped, seen, stack = [], set(), list((root.get("dependencies") or {}).keys())
    while stack:
        n = stack.pop()
        if n in seen:
            continue
        seen.add(n)
        pj = _pkg_json(n)
        if pj is None:
            continue
        lic = _lic_of(pj)
        shipped.append({"name": n, "version": pj.get("version"), "licence": lic,
                        "class": classify(lic)})
        stack += list((pj.get("dependencies") or {}).keys())
    dev = []
    for n in (root.get("devDependencies") or {}):
        pj = _pkg_json(n)
        if pj:
            lic = _lic_of(pj)
            dev.append({"name": n, "version": pj.get("version"), "licence": lic,
                        "class": classify(lic)})
    key = lambda o: o["name"]  # noqa: E731
    return sorted(shipped, key=key), sorted(dev, key=key)


def bundled_assets() -> list[str]:
    pats = ["**/*.hef", "**/*.onnx", "**/*.pt", "**/*.ckpt", "**/*.hex", "**/*.bin",
            "**/*.ino", "**/*.wav", "**/*.ttf", "**/*.woff*", "**/*.stl", "**/*.step",
            "**/*.kicad*", "**/*.uf2"]
    skip = ("node_modules", "/env", "/.git", "dist/", "__pycache__")
    out = set()
    for p in pats:
        for f in glob.glob(os.path.join(ROOT, p), recursive=True):
            r = os.path.relpath(f, ROOT)
            if not any(s in "/" + r for s in skip):
                out.add(r)
    return sorted(out)


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--out", default=".")
    a = ap.parse_args()
    py = python_licences(dependency_closure(project_requirements()))
    shipped, dev = npm_licences()
    assets = bundled_assets()
    res = {"python": py, "npm_shipped": shipped, "npm_dev": dev, "assets": assets}
    os.makedirs(a.out, exist_ok=True)
    with open(os.path.join(a.out, "licence_audit.json"), "w") as f:
        json.dump(res, f, indent=1)

    def counts(rows):
        c = {}
        for r in rows:
            c[r["class"]] = c.get(r["class"], 0) + 1
        return ", ".join(f"{k} {v}" for k, v in sorted(c.items()))

    L = ["# Licence audit (S3)", "", "Project licence: MIT.", "",
         f"- Python (pyproject dependencies + what they pull in): {len(py)} packages: {counts(py)}",
         f"- Frontend, shipped in the build: {len(shipped)} packages: {counts(shipped)}",
         f"- Frontend, dev only (not shipped): {len(dev)} packages: {counts(dev)}",
         f"- Bundled assets to check by hand: {len(assets)}", ""]
    for title, rows in (("Python", py), ("Frontend (shipped)", shipped), ("Frontend (dev)", dev)):
        flagged = [r for r in rows if r["class"] != "permissive"]
        L += [f"## {title}: not plainly permissive ({len(flagged)})", ""]
        L += [f"- `{r['name']}` {r['version']}: {r['licence'] or '(none given)'} → {r['class']}"
              for r in flagged] or ["- none"]
        L.append("")
    L += ["## Bundled assets", ""] + [f"- `{x}`" for x in assets]
    md = "\n".join(L) + "\n"
    with open(os.path.join(a.out, "licence_audit.md"), "w") as f:
        f.write(md)
    print(md)


if __name__ == "__main__":
    main()
