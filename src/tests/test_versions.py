import pytest

from src.shared import versions as v


def test_parse_release_and_dev_build():
    r = v.parse("v0.12")
    assert r.numbers == (0, 12) and not r.is_dev and r.tag == "v0.12"
    d = v.parse("v0.12-35-gc5e74361")
    assert d.numbers == (0, 12) and d.ahead == 35 and d.commit == "c5e74361" and d.is_dev


@pytest.mark.parametrize("text", ["unknown", "", None, "0.12", "v0.12-beta", "saviour-update"])
def test_unreadable_versions(text):
    assert v.parse(text) is None
    assert v.compare(text, "v0.12") is None
    assert not v.update_available(text, "v0.13")


@pytest.mark.parametrize("a,b,want", [
    ("v0.13", "v0.12", 1),
    ("v0.9", "v0.12", -1),          # numeric, not string, order
    ("v0.5.0", "v0.5", 0),
    ("v0.12.1", "v0.12", 1),
    ("v0.12-3-gabc", "v0.12", 1),   # a dev build is past its tag
    ("v0.12-3-gabc", "v0.13", -1),
    ("v1.0", "v0.99", 1),
])
def test_compare(a, b, want):
    assert v.compare(a, b) == want


def test_update_offers_only_a_newer_release():
    assert v.update_available("v0.12", "v0.13")
    assert v.update_available("v0.12-35-gc5e74361", "v0.13")
    assert not v.update_available("v0.12-35-gc5e74361", "v0.12")
    assert not v.update_available("v0.13", "v0.13")
    assert not v.update_available("v0.13", "v0.12")


def test_is_release_tag():
    assert v.is_release_tag("v0.12")
    assert not v.is_release_tag("v0.12-1-gabc")
    assert not v.is_release_tag("main")
