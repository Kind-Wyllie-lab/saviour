"""A managed block in /boot/firmware/config.txt that a module writes itself
(saviour.service runs as root): the lines between BEGIN and END markers are
replaced as a whole, everything else is left alone. Takes effect at the next
boot. The TTL module's LED strips keep their own copy of this pattern
(variants/ttl/led_strip.py), which also comments out clashing hand-written
lines."""

from __future__ import annotations

import os

BOOT_CONFIG_TXT = "/boot/firmware/config.txt"


def without_block(text: str, begin: str, end: str) -> list[str]:
    """*text*'s lines with the block (markers included) taken out."""
    out, inside = [], False
    for ln in text.splitlines():
        if ln.strip() == begin:
            inside = True
            continue
        if inside:
            if ln.strip() == end:
                inside = False
            continue
        out.append(ln)
    return out


def rewrite_block(text: str, begin: str, end: str, lines: list[str]) -> str:
    """*text* with the block replaced by *lines* (no block when empty),
    placed last under ``[all]``."""
    out = without_block(text, begin, end)
    while out and not out[-1].strip():
        out.pop()
    if lines:
        out += ["", begin, "[all]", *lines, end]
    return "\n".join(out) + "\n"


def sync_block(path: str, begin: str, end: str, lines: list[str]) -> bool:
    """Write the block into *path*; True when the file changed."""
    with open(path) as f:
        old = f.read()
    new = rewrite_block(old, begin, end, lines)
    if new == old:
        return False
    tmp = path + ".saviour-tmp"
    with open(tmp, "w") as f:
        f.write(new)
    os.replace(tmp, path)
    return True
