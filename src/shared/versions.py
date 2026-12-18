"""SAVIOUR version strings, compared the same way everywhere.

A version is what ``git describe`` writes into ``src/__version__.py``:
``v0.12`` (a release tag), ``v0.12-35-gc5e74361`` (35 commits after v0.12:
a development build) or anything else (``unknown``, a hand-made ZIP's
name), which compares as unknown. The frontend twin is
``src/controller/frontend/src/basic/utils/versions.js``. Pure, stdlib only.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

_RE = re.compile(r"^v(\d+(?:\.\d+)*)(?:-(\d+)-g([0-9a-f]+))?(?:-dirty)?$")


@dataclass(frozen=True)
class Version:
    numbers: tuple[int, ...]  # (0, 12) for v0.12
    ahead: int = 0  # commits after the tag (a development build when > 0)
    commit: str = ""

    @property
    def tag(self) -> str:
        return "v" + ".".join(str(n) for n in self.numbers)

    @property
    def is_dev(self) -> bool:
        return self.ahead > 0


def parse(text: str | None) -> Version | None:
    """``Version`` for a release tag or git-describe string, else None."""
    m = _RE.match((text or "").strip())
    if not m:
        return None
    nums = tuple(int(n) for n in m.group(1).split("."))
    while len(nums) > 1 and nums[-1] == 0:  # v0.5.0 == v0.5
        nums = nums[:-1]
    return Version(nums, int(m.group(2) or 0), m.group(3) or "")


def is_release_tag(text: str | None) -> bool:
    v = parse(text)
    return v is not None and not v.is_dev and not (text or "").endswith("-dirty")


def compare(a: str | None, b: str | None) -> int | None:
    """-1 / 0 / 1 as a is older / the same / newer than b; None if either
    can't be read. A development build is newer than its own tag."""
    va, vb = parse(a), parse(b)
    if va is None or vb is None:
        return None
    ka, kb = (_pad(va.numbers, vb.numbers), va.ahead), (_pad(vb.numbers, va.numbers), vb.ahead)
    return (ka > kb) - (ka < kb)


def update_available(running: str | None, latest_release: str | None) -> bool:
    """Whether ``latest_release`` should be offered as an update: a newer
    release than the running one. A development build is never offered
    its own or an older release as an update."""
    return compare(latest_release, running) == 1


def _pad(nums: tuple[int, ...], other: tuple[int, ...]) -> tuple[int, ...]:
    return nums + (0,) * (len(other) - len(nums))
