import json

from src.shared import build_id as b


def _tree(root):
    (root / "src" / "modules").mkdir(parents=True)
    (root / "src" / "modules" / "m.py").write_text("x = 1\n")
    (root / "pyproject.toml").write_text("[project]\n")
    return root


def test_build_follows_module_code(tmp_path):
    r = _tree(tmp_path)
    first = b.compute(str(r))
    assert len(first) == 16 and b.compute(str(r)) == first
    (r / "src" / "modules" / "m.py").write_text("x = 2\n")
    assert b.compute(str(r)) != first


def test_clutter_caches_and_frontend_dont_change_the_build(tmp_path):
    r = _tree(tmp_path)
    first = b.compute(str(r))
    (r / "notes.txt").write_text("scratch")
    (r / "MagicMock").mkdir()
    (r / "MagicMock" / "x.log").write_text("litter")
    (r / "src" / "modules" / "__pycache__").mkdir()
    (r / "src" / "modules" / "__pycache__" / "m.cpython-311.pyc").write_text("c")
    fe = r / "src" / "controller" / "frontend" / "src"
    fe.mkdir(parents=True)
    (fe / "App.jsx").write_text("export default 1")
    (r / "src" / "saviour.egg-info").mkdir()
    (r / "src" / "saviour.egg-info" / "PKG-INFO").write_text("x")
    (r / b.BUILD_FILE).write_text("{}")
    (r / "src" / "__version__.py").write_text('__version__ = "v9.9-1-gabc"\n')
    assert b.compute(str(r)) == first


def test_read_installed(tmp_path):
    assert b.read_installed(str(tmp_path)) == ""
    (tmp_path / b.BUILD_FILE).write_text(b.stamp("abc", "v1", "t"))
    assert b.read_installed(str(tmp_path)) == "abc"
    assert json.loads((tmp_path / b.BUILD_FILE).read_text())["version"] == "v1"
    (tmp_path / b.BUILD_FILE).write_text("garbage")
    assert b.read_installed(str(tmp_path)) == ""


def _zip_of(root, dest, top="saviour-v1.2"):
    import zipfile
    with zipfile.ZipFile(dest, "w") as z:
        for p in sorted(root.rglob("*")):
            if p.is_file():
                z.write(p, f"{top}/{p.relative_to(root)}" if top else str(p.relative_to(root)))
    return str(dest)


def test_counts_matches_the_file_walk(tmp_path):
    r = _tree(tmp_path)
    (r / "src" / "modules" / "__pycache__").mkdir()
    (r / "src" / "modules" / "__pycache__" / "m.pyc").write_text("c")
    (r / "src" / "controller" / "frontend").mkdir(parents=True)
    (r / "src" / "controller" / "frontend" / "a.js").write_text("1")
    (r / "notes.txt").write_text("x")
    walked = set(b._files(str(r)))
    every = {str(p.relative_to(r)) for p in r.rglob("*") if p.is_file()}
    assert {f for f in every if b.counts(f)} == walked


def test_package_installed_after_the_files_are_copied_over(tmp_path):
    pkg = _tree(tmp_path / "pkg")
    (pkg / "src" / "controller").mkdir()
    (pkg / "src" / "controller" / "c.py").write_text("new\n")
    (pkg / "README.md").write_text("not part of the build")
    z = _zip_of(pkg, tmp_path / "p.zip")
    dev = _tree(tmp_path / "dev")
    (dev / "src" / "modules" / "m.py").write_text("old\n")
    assert b.package_installed(z, str(dev)) is False        # waiting
    import shutil
    shutil.copytree(pkg, dev, dirs_exist_ok=True)          # the install (rsync)
    (dev / "src" / "modules" / "stale.py").write_text("left over")
    (dev / "notes.txt").write_text("clutter")
    assert b.package_installed(z, str(dev)) is True
    assert b.package_installed(_zip_of(pkg, tmp_path / "flat.zip", top=None), str(dev))
    (dev / "src" / "controller" / "c.py").write_text("edited\n")
    assert b.package_installed(z, str(dev)) is False
