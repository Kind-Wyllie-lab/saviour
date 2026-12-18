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
