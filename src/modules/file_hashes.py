"""SHA-256 hashes for recorded files (plans/recording-file-hashing.md).

A file is hashed when it is staged for export, on one low-priority worker
thread (a 60-min segment takes ~10 s to read from an SD card, too long for
the staging caller), into a local ledger:

    <recording_folder>/hashes/<filename>.sha256      (sha256sum format)

At export the copy is hashed as it streams, which checks the ledger entry
(or stands in for a missing one), and each module folder on the share gets
a standard ``SHA256SUMS``, so a folder can be checked anywhere with
``sha256sum -c SHA256SUMS``.
"""

from __future__ import annotations

import hashlib
import logging
import os
import queue
import threading

CHUNK = 1024 * 1024
SUMS_NAME = "SHA256SUMS"
# Beside SHA256SUMS: files the module held back (changed after staging), so
# a check of the share alone sees them (tools/verify_session.py).
QUARANTINE_NAME = "QUARANTINED.json"
_LOG = logging.getLogger(__name__)


def sha256_file(path: str, chunk: int = CHUNK) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while buf := f.read(chunk):
            h.update(buf)
    return h.hexdigest()


def sums_line(digest: str, name: str) -> str:
    """One `sha256sum` line (text mode: two spaces)."""
    return f"{digest}  {name}\n"


def parse_sums(text: str) -> dict[str, str]:
    """`sha256sum` output → {name: digest}. Accepts the binary marker
    (`<hex> *name`); skips blank and malformed lines."""
    out: dict[str, str] = {}
    for line in text.splitlines():
        line = line.rstrip("\r")
        if len(line) < 67 or line[64] != " " or line[65] not in " *":
            continue
        digest = line[:64].lower()
        if all(c in "0123456789abcdef" for c in digest):
            out[line[66:]] = digest
    return out


def _write_atomic(path: str, text: str) -> None:
    tmp = f"{path}.tmp"
    with open(tmp, "w") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


class HashLedger:
    """One `<name>.sha256` per data file, outside to_export/ so the export
    pass never takes a sidecar for data. Survives restarts."""

    def __init__(self, folder: str):
        self.folder = folder
        os.makedirs(folder, exist_ok=True)

    def _path(self, name: str) -> str:
        return os.path.join(self.folder, f"{os.path.basename(name)}.sha256")

    def get(self, name: str) -> str | None:
        try:
            with open(self._path(name)) as f:
                return parse_sums(f.read()).get(os.path.basename(name))
        except OSError:
            return None

    def put(self, name: str, digest: str) -> None:
        name = os.path.basename(name)
        _write_atomic(self._path(name), sums_line(digest, name))

    def remove(self, name: str) -> None:
        try:
            os.remove(self._path(name))
        except FileNotFoundError:
            pass


class StagingHasher:
    """Hashes staged files into the ledger on one background thread.

    Lowered CPU priority; a file already in the ledger, or gone by the time
    its turn comes (exported meanwhile: the export hashed it), is skipped.
    """

    def __init__(self, ledger: HashLedger, nice: int = 10):
        self.ledger = ledger
        self._nice = nice
        self._q: queue.Queue[str] = queue.Queue()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

    def submit(self, path: str) -> None:
        self._q.put(path)
        with self._lock:
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(
                    target=self._run, daemon=True, name="staging-hasher")
                self._thread.start()

    def join(self, timeout: float | None = None) -> None:
        """Wait until every submitted file is done (tests, shutdown)."""
        self._q.join() if timeout is None else self._join_with_timeout(timeout)

    def _join_with_timeout(self, timeout: float) -> None:
        done = threading.Event()
        threading.Thread(target=lambda: (self._q.join(), done.set()),
                         daemon=True).start()
        done.wait(timeout)

    def _run(self) -> None:
        try:
            os.setpriority(os.PRIO_PROCESS, threading.get_native_id(), self._nice)
        except (OSError, AttributeError):
            pass
        while True:
            try:
                path = self._q.get(timeout=30)
            except queue.Empty:
                return
            try:
                name = os.path.basename(path)
                if self.ledger.get(name) is None and os.path.isfile(path):
                    self.ledger.put(name, sha256_file(path))
            except FileNotFoundError:
                pass                    # exported (and hashed) meanwhile
            except Exception as e:      # noqa: BLE001 -- export hashes it instead
                _LOG.warning(f"Could not hash {path} at staging: {e}")
            finally:
                self._q.task_done()


def append_sums(folder: str, entries: dict[str, str]) -> None:
    """Add/replace `entries` in `<folder>/SHA256SUMS` (one writer per module
    folder). A re-exported file replaces its line, so a retried pass never
    leaves duplicates."""
    if not entries:
        return
    path = os.path.join(folder, SUMS_NAME)
    try:
        with open(path) as f:
            current = parse_sums(f.read())
    except FileNotFoundError:
        current = {}
    current.update(entries)
    _write_atomic(path, "".join(sums_line(d, n) for n, d in sorted(current.items())))


def add_quarantined(folder: str, name: str, info: dict) -> None:
    """Add/replace `name` in `<folder>/QUARANTINED.json`
    ({name: {staged_sha256, now_sha256, reason, held_in, at}})."""
    import json
    path = os.path.join(folder, QUARANTINE_NAME)
    try:
        with open(path) as f:
            current = json.load(f)
        if not isinstance(current, dict):
            current = {}
    except (FileNotFoundError, ValueError):
        current = {}
    current[name] = info
    _write_atomic(path, json.dumps(current, indent=1, sort_keys=True) + "\n")
