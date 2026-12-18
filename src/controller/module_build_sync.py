"""The controller's build is the rig's build (plans/module-version-sync.md).

Pure bookkeeping, no I/O: the controller feeds it what modules report
(heartbeat ``build``, ``build_pinned``, ``missing_packages``, ``recording``)
and the answers to ``update_saviour``, and asks it which modules to update
now (``due``). The caller sends the commands and calls ``sent``.

A module's ``state``:

- ``current``: on the controller's build.
- ``updating``: an update was sent and hasn't come back yet.
- ``behind``: on another build (or an old module that reports none); updated
  automatically when it isn't recording: 3 attempts 2 min apart, then
  hourly, counted again from 0 when the controller's build changes.
- ``pinned``: behind, but ``update.pinned`` is set on it: left alone.
- ``needs_packages``: on the build, but the code needs Python packages that
  aren't installed there (no internet on modules: install by hand).
- ``unknown``: the controller has no build to compare with yet (no staged
  package, or an uploaded one not installed on the controller).

``behind``, ``updating``, ``pinned`` and ``needs_packages`` all count as
*mixed* for the session gate.
"""

from __future__ import annotations

from dataclasses import dataclass, field

FAST_ATTEMPTS = 3
FAST_RETRY_S = 120
SLOW_RETRY_S = 3600
MAX_PARALLEL = 2          # package downloads at once (a rig powering up together)
UPDATE_TIMEOUT_S = 6 * 60  # sent, but no new build reported by then = failed

MIXED_STATES = frozenset({"behind", "updating", "pinned", "needs_packages"})


@dataclass
class _Mod:
    build: str | None = None       # None = never reported (pre-sync module code)
    pinned: bool = False
    missing: list = field(default_factory=list)
    recording: bool = False
    online: bool = True
    target: str | None = None      # the reference the attempt count is for
    attempts: int = 0
    last_attempt: float = float("-inf")
    sent_at: float | None = None   # in flight since
    last_error: str = ""


class ModuleBuildSync:
    def __init__(self) -> None:
        self.reference: str | None = None
        self._mods: dict[str, _Mod] = {}

    # ── inputs ──────────────────────────────────────────────────────────
    def set_reference(self, build: str | None) -> None:
        self.reference = build or None

    def observe(self, module_id: str, *, build: str | None, pinned: bool = False,
                missing: list | None = None, recording: bool = False,
                now: float = 0.0) -> None:
        """A heartbeat. A module that reports the reference build has
        finished any update in flight."""
        m = self._mods.setdefault(module_id, _Mod())
        m.build, m.pinned = build, bool(pinned)
        m.missing, m.recording, m.online = list(missing or []), bool(recording), True
        if m.sent_at is not None and self.reference and build == self.reference:
            m.sent_at, m.last_error = None, ""

    def offline(self, module_id: str) -> None:
        if module_id in self._mods:
            self._mods[module_id].online = False

    def forget(self, module_id: str) -> None:
        self._mods.pop(module_id, None)

    def sent(self, module_id: str, now: float) -> None:
        m = self._mods.setdefault(module_id, _Mod())
        if m.target != self.reference:
            m.target, m.attempts = self.reference, 0
        m.attempts += 1
        m.last_attempt, m.sent_at = now, now

    def update_result(self, module_id: str, ok: bool, output: str = "",
                      now: float = 0.0) -> None:
        """The module's final answer to update_saviour. Success means it is
        restarting: still in flight until it reports the new build."""
        m = self._mods.get(module_id)
        if m is None or m.sent_at is None:
            return
        if not ok:
            m.sent_at, m.last_error = None, output or "update failed"

    def reports_build(self, module_id: str) -> bool:
        """Whether the module's code reports a build at all (code from
        before version sync doesn't, and takes no ``force`` argument)."""
        m = self._mods.get(module_id)
        return m is not None and m.build is not None

    # ── outputs ─────────────────────────────────────────────────────────
    def _expire(self, m: _Mod, now: float) -> None:
        if m.sent_at is not None and now - m.sent_at > UPDATE_TIMEOUT_S:
            m.sent_at = None
            m.last_error = m.last_error or (
                "No new build reported after the update (did it restart?)")

    def state(self, module_id: str, now: float = 0.0) -> str:
        m = self._mods.get(module_id)
        if m is None or not self.reference:
            return "unknown"
        self._expire(m, now)
        if m.sent_at is not None:
            return "updating"
        if m.build != self.reference:
            return "pinned" if m.pinned else "behind"
        return "needs_packages" if m.missing else "current"

    def info(self, module_id: str, now: float = 0.0) -> dict:
        m = self._mods.get(module_id) or _Mod()
        st = self.state(module_id, now)
        out = {"build": m.build or "", "build_state": st,
               "build_error": m.last_error if st in ("behind", "pinned") else ""}
        if st == "needs_packages":
            out["build_error"] = ("Needs Python packages (install with internet "
                                  "access): " + ", ".join(m.missing))
        return out

    def due(self, now: float) -> list[str]:
        """Modules to send update_saviour to now, at most MAX_PARALLEL in
        flight. Never a recording, offline or pinned one."""
        if not self.reference:
            return []
        in_flight = sum(1 for mid in self._mods
                        if self.state(mid, now) == "updating")
        out = []
        for mid, m in sorted(self._mods.items()):
            if in_flight + len(out) >= MAX_PARALLEL:
                break
            if self.state(mid, now) != "behind" or m.recording or not m.online:
                continue
            attempts = m.attempts if m.target == self.reference else 0
            wait = FAST_RETRY_S if attempts < FAST_ATTEMPTS else SLOW_RETRY_S
            if attempts == 0 or now - m.last_attempt >= wait:
                out.append(mid)
        return out

    def mixed(self, module_ids, now: float = 0.0) -> list[str]:
        """Which of ``module_ids`` aren't on the controller's build."""
        return [mid for mid in module_ids if self.state(mid, now) in MIXED_STATES]
