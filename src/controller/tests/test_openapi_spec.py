"""docs/openapi.yaml (served at /api/v1/openapi.json) lists every route the
/api/v1 blueprint registers, with its methods (validation S4: it had fallen
three routes behind)."""

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[3]


def _code_routes():
    code = (ROOT / "src/controller/rest_api.py").read_text()
    out = set()
    for m in re.finditer(r'@bp\.(get|post|put|patch|delete|route)\(\s*"([^"]+)"'
                         r'(?:[^)]*methods=\[([^\]]*)\])?', code):
        if m.group(3):
            methods = [x.strip(" \"'").upper() for x in m.group(3).split(",")]
        else:
            methods = ["GET" if m.group(1) == "route" else m.group(1).upper()]
        path = re.sub(r"<(?:\w+:)?\w+>", "{}", m.group(2)).rstrip("/") or "/"
        out |= {(x, path) for x in methods}
    return out


def _spec_routes():
    spec = yaml.safe_load((ROOT / "docs/openapi.yaml").read_text())
    out = set()
    for path, ops in spec["paths"].items():
        p = re.sub(r"\{\w+\}", "{}", path.replace("/api/v1", "", 1)).rstrip("/") or "/"
        out |= {(m.upper(), p) for m in ops if m in ("get", "post", "put", "patch", "delete")}
    return out


def test_every_route_is_in_the_spec():
    code = _code_routes()
    assert len(code) > 25          # the regex still finds the routes
    assert code - _spec_routes() == set()


def test_the_spec_lists_no_route_that_doesnt_exist():
    assert _spec_routes() - _code_routes() == set()
