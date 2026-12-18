#!/usr/bin/env python3
"""
Module Export Manager

This class is used to send files to either a controller or NAS running a samba server.

Files are typically recorded to /var/lib/saviour/recordings/pending/
Upon completion they are moved to /var/lib/saviour/recordings/to_export/
Once exported they are moved to /var/lib/saviour/recordings/exported/
Old, exported files may be deleted from there when required.

Author: Andrew SG
Created: 12/06/2025
"""

import datetime
import hashlib
import json
import logging
import os
import pathlib
import re
import shutil
import subprocess
import threading
import time

from src.modules.config import Config, sanitise_config
from src.modules.file_hashes import (
    QUARANTINE_NAME,
    SUMS_NAME,
    HashLedger,
    StagingHasher,
    add_quarantined,
    append_sums,
)
from src.shared import timestamps
from src.shared.cifs import cifs_mount_cmd

_COPY_CHUNK = 4 * 1024 * 1024
# How often an export reports its progress to the controller (the session
# page shows files / bytes done per module).
PROGRESS_INTERVAL_S = 1.0


def _copy_with_progress(src: str, dst: str, on_chunk=None) -> str:
    """shutil.copy2 in chunks, calling `on_chunk(n_bytes)` after each.
    Returns the SHA-256 of what was read from `src` (free: it's read anyway)."""
    h = hashlib.sha256()
    with open(src, "rb") as fsrc, open(dst, "wb") as fdst:
        while True:
            buf = fsrc.read(_COPY_CHUNK)
            if not buf:
                break
            h.update(buf)
            fdst.write(buf)
            if on_chunk is not None:
                on_chunk(len(buf))
    shutil.copystat(src, dst)
    return h.hexdigest()


def _hash_throttled(path: str, mbit_per_s: float = 0) -> str:
    """Read `path` back and hash it, at most `mbit_per_s` (0 = no limit).

    The read-back of the share copy comes in on the module's link, which the
    egress `tc` shaping doesn't cover; pacing it keeps a recording module's
    PTP traffic clear of a full-speed burst."""
    h = hashlib.sha256()
    bytes_per_s = mbit_per_s * 1e6 / 8 if mbit_per_s and mbit_per_s > 0 else 0
    start = time.monotonic()
    done = 0
    with open(path, "rb") as f:
        while buf := f.read(_COPY_CHUNK):
            h.update(buf)
            done += len(buf)
            if bytes_per_s:
                ahead = done / bytes_per_s - (time.monotonic() - start)
                if ahead > 0:
                    time.sleep(ahead)
    return h.hexdigest()


class _ReadbackMismatchError(Exception):
    """The share copy read back differs from what was sent."""


class _SourceChangedError(Exception):
    """The local file no longer matches the hash taken at staging."""


class _ExportProgress:
    """Files and bytes done for one export pass, reported through
    `send(dict)` at most every PROGRESS_INTERVAL_S (plus a final report)."""

    def __init__(self, send, export_path, files: list[str], folder: str):
        self._send = send
        self.export_path = export_path
        self.files_total = len(files)
        self.bytes_total = 0
        for name in files:
            try:
                self.bytes_total += os.path.getsize(os.path.join(folder, name))
            except OSError:
                pass
        self.files_done = 0
        self.bytes_done = 0
        self.current_file = None
        self._last = 0.0

    def start_file(self, name: str) -> None:
        self.current_file = name
        self._report()

    def add_bytes(self, n: int) -> None:
        self.bytes_done += n
        self._report()

    def end_file(self, size: int, copied: int) -> None:
        # A failed copy still moves on: count the file, correct the bytes.
        self.files_done += 1
        self.bytes_done += max(0, size - copied)
        self._report()

    def finish(self) -> None:
        self.current_file = None
        self._report(force=True)

    def _report(self, force: bool = False) -> None:
        now = time.monotonic()
        if not force and now - self._last < PROGRESS_INTERVAL_S:
            return
        self._last = now
        try:
            self._send({
                "export_path": self.export_path,
                "files_total": self.files_total,
                "files_done": self.files_done,
                "bytes_total": self.bytes_total,
                "bytes_done": min(self.bytes_done, self.bytes_total),
                "current_file": self.current_file,
            })
        except Exception:  # noqa: BLE001 -- progress must never break an export
            pass


class Export:
    """Manages Samba based file exports"""
    shape_traffic = True  # see __init__

    def __init__(self, module_id: str, config: Config, shape_traffic: bool = True):
        self.module_id = module_id
        self.config = config
        self.logger = logging.getLogger(__name__)

        # Local SD card context
        # pending_folder mirrors Recording.recording_folder (recording.py) --
        # both derive it the same way from the same config key, rather than
        # Export reaching into Recording for it. Recording owns creating it;
        # Export only needs it to read, for summarize_recording_state() below.
        self.pending_folder = f'{self.config.get("recording.recording_folder")}/pending'
        self.to_export_folder = f'{self.config.get("recording.recording_folder")}/to_export'
        self.exported_folder = f'{self.config.get("recording.recording_folder")}/exported'
        os.makedirs(self.to_export_folder, exist_ok=True)
        os.makedirs(self.exported_folder, exist_ok=True)
        self._queue_unhashed()
        self.mount_point = "/mnt/export"  # This is where the samba share gets mounted
        # Set by the module: called with a progress dict during each export.
        self.on_progress = None
        # Set by the module: called with an export_integrity_fault dict.
        self.on_integrity_fault = None

        # Samba details (configurable)
        self.samba_share_ip = None
        self.samba_share_path = None # The name of the top level folder on the samba share
        self.samba_share_username = None
        self.samba_share_password = None
        # Last traffic-shaping (tc) failure, if any; None once shaping applies
        # cleanly. Set + logged at ERROR by _apply_traffic_control_filter() so a
        # config push that changed max_bitrate_mb but silently failed to re-rate
        # the egress qdisc leaves a trace, rather than the save just reporting
        # success. Kept as an attribute for a future health/readiness surface.
        self.tc_last_error: str | None = None
        # eth0's egress qdisc is Pi-wide: on a dual_camera Pi only camera 0
        # shapes it (its filter matches all SMB traffic to the share, so both
        # cameras share one limit). Two processes rebuilding it at once
        # collided and left it unshaped.
        self.shape_traffic = shape_traffic
        self._update_samba_settings()

        self.exporting = False # Flag to indicate whether export in progress
        self._export_lock = threading.Lock()  # Guards exporting flag and staged_for_export

        # Staged files for export
        self.session_files = [] # Record of all recorded files in the session
        self.session_name = None
        self.staged_for_export = []
        self.recording_name = None # Should be set by recording manager - expect something akin to habitat6_cohort3/140126/camera_dc71/
        self.export_path = None # Set here - the full export path e.g. /mnt/export/habitat6_cohort3/140126/camera_dc71/

        # Create mount point directory if it doesn't exist
        try:
            os.makedirs(self.mount_point, exist_ok=True)
            self.logger.info(f"Created mount point directory: {self.mount_point}")
        except Exception as e:
            self.logger.error(f"Failed to create mount point directory: {e}")


    # SHA-256 per file, taken at staging (plans/recording-file-hashing.md).
    # Lazy, so an Export built without __init__ (tests) still has them.
    @property
    def hash_ledger(self) -> HashLedger:
        led = self.__dict__.get("_hash_ledger")
        if led is None:
            led = self._hash_ledger = HashLedger(
                f'{self.config.get("recording.recording_folder")}/hashes')
        return led

    def _queue_unhashed(self) -> None:
        """Files staged before a restart (or before hashing shipped) with
        no hash yet: hash them now rather than at export."""
        try:
            for name in sorted(os.listdir(self.to_export_folder)):
                if (not name.startswith("PENDING_")
                        and self.hash_ledger.get(name) is None):
                    self.hasher.submit(os.path.join(self.to_export_folder, name))
        except OSError:
            pass

    @property
    def hasher(self) -> StagingHasher:
        h = self.__dict__.get("_hasher")
        if h is None:
            h = self._hasher = StagingHasher(self.hash_ledger)
        return h

    def _setup_export(self, export_path: str) -> bool:
        """Set up an export
        - Mount samba share
        - Create the export folder on the mounted share
        - Ensure it has write permissions
        """
        # Mount the share
        if not self._mount_share():
            return False

        # Create export folder on mounted share
        export_path = self._format_export_path(export_path)
        self._create_export_path(export_path)

        self.logger.info(f"Attempting to set permissions on {export_path}")

        # Set write permissions on export path
        try:
            os.chmod(export_path, 0o777)  # rwxrwxrwx - full permissions
            self.logger.info(f"Set permissions on experiment folder: {export_path}")
            return export_path
        except Exception as e:
            self.logger.warning(f"Could not set permissions on experiment folder: {e}")
            return False


    def _setup_recovered_export(self, session_name: str):
        """Like _setup_export but writes to _recovered/{session}/{date}/{module}/.

        Used when files from an interrupted session cannot be routed to their
        original session directory (e.g. due to permissions or the directory
        not existing on the NAS).
        """
        if not self._mount_share():
            return False
        date_str = self.facade.get_utc_date(time.time())
        module_name = self.facade.get_module_name()
        path = os.path.join(
            self.mount_point, "_recovered", session_name, date_str, module_name
        )
        if not self._create_export_path(path):
            return False
        try:
            os.chmod(path, 0o777)
        except Exception:
            pass
        self.logger.info(f"Using recovered export path: {path}")
        return path

    @staticmethod
    def _extract_date_from_filename(filename: str) -> str | None:
        """UTC recording date (YYYYMMDD) from the segment marker every
        recording filename carries -- "(<segment>_YYYYMMDD-HHMMSS)" -- or None
        for a file without one (config/journal exports), which then falls
        back to the current date."""
        m = re.search(r"\(\d+_(\d{8})-\d{6}\)", filename)
        return m.group(1) if m else None

    def _extract_session_from_filename(self, filename: str):
        """Extract the session name prefix from a recorded filename.

        Filenames follow the pattern:
            {session_name}_{animal_id}_{short_module_id}_{rest}
        e.g. habitat6-20260415-111025_A1_a349_(0_20260415-111025).ts

        The short module ID is the last dash- or underscore-separated component
        of self.module_id (e.g. "a349" from "camera-module-a349", "4703" from
        "microphone_4703").  Filenames use the short form with the module's
        display name, not its type (mic files say "audiomoth_4703", hailo
        "ai camera_3606"), so the full-id marker never matches for those.
        Without the short-ID fallback, leftover files from an earlier session
        get exported into whichever session triggered the export.
        """
        short_id = self.module_id.split("-")[-1].split("_")[-1]
        for strip_animal_id, marker in (
            (False, f"_{self.module_id}_"),
            (True,  f"_{short_id}_"),
        ):
            idx = filename.find(marker)
            if idx > 0:
                prefix = filename[:idx]
                if strip_animal_id:
                    # prefix is "{session_name}_{animal_id}"; strip the animal_id suffix
                    last_sep = prefix.rfind("_")
                    if last_sep > 0:
                        return prefix[:last_sep]
                return prefix
        return None

    def session_from_filename(self, filename: str) -> str:
        """Session name of a recorded filename; the text before the first
        underscore when the module ID isn't in it."""
        return (self._extract_session_from_filename(filename)
                or filename.split("_", maxsplit=1)[0])


    def summarize_recording_state(self, session_name: str = None) -> dict:
        """Summarize local recording-pipeline state (pending/to_export/exported),
        grouped by session, without ever returning raw filenames.

        This is what the controller polls to give the frontend visibility
        into a module's *local* state -- data that never touches the NAS
        (remote or otherwise) until export actually happens, so today's
        share-side file browser has no way to see it at all. A habitat
        session can have 16 modules producing files continuously for weeks,
        so this must stay small and cheap regardless of how many files are
        actually on disk -- counts/sizes/timestamps only, never filenames.

        Pass session_name to get just that session's breakdown per stage;
        omit it to get every session currently represented on disk (useful
        for spotting files stuck under an unexpected/old session name, e.g.
        if the exported folder didn't auto-clear).
        """
        folders = {
            "pending": self.pending_folder,
            "to_export": self.to_export_folder,
            "exported": self.exported_folder,
        }
        result = {}
        for stage, folder in folders.items():
            try:
                filenames = os.listdir(folder)
            except OSError:
                filenames = []
            by_session: dict = {}
            for fn in filenames:
                full_path = os.path.join(folder, fn)
                if not os.path.isfile(full_path):
                    continue
                session = self._extract_session_from_filename(fn) or "_unknown"
                by_session.setdefault(session, []).append(full_path)

            if session_name is not None:
                result[stage] = self._summarize_paths(by_session.get(session_name, []))
            else:
                result[stage] = {
                    session: self._summarize_paths(paths)
                    for session, paths in by_session.items()
                }
        return result

    def _summarize_paths(self, paths: list) -> dict:
        """Reduce a list of file paths to counts/sizes/timestamps only --
        never the paths/filenames themselves. See summarize_recording_state()."""
        sizes = []
        mtimes = []
        for p in paths:
            try:
                st = os.stat(p)
            except OSError:
                continue
            sizes.append(st.st_size)
            mtimes.append(st.st_mtime)
        return {
            "count": len(paths),
            "total_bytes": sum(sizes),
            "oldest_mtime": min(mtimes) if mtimes else None,
            "newest_mtime": max(mtimes) if mtimes else None,
        }


    def export_staged(self, export_path: str = None) -> dict:
        """Export all files in to_export/, routing each file to its correct
        session folder on the NAS (derived from the filename prefix).

        Returns:
            dict mapping session name → True (success) / False (failure).
            The triggered session (first component of export_path) is always
            present in the result so callers can check it directly.
        """
        triggered_session = export_path.split('/', maxsplit=1)[0] if export_path and '/' in export_path else export_path

        with self._export_lock:
            if self.exporting:
                self.logger.warning("Export already in progress; ignoring concurrent call")
                return {triggered_session: False} if triggered_session else {}
            # Under the lock with `exporting` False, no copy of ours is in
            # flight, so any PENDING_ file here was stranded by a crash or
            # reboot mid-copy.
            all_files = self._recover_stranded_pending(
                os.listdir(self.to_export_folder))
            self.staged_for_export = all_files
            self.exporting = True

        self.logger.info(f"Attempting to export {all_files}")

        try:
            # Group files by (session, recording date). The date comes from the
            # segment start embedded in each filename, not the clock at export
            # time -- that is wrong right after a power-loss reboot (no RTC, PTP
            # not yet converged), and would put a multi-day session's segments
            # under the day they happened to be exported.
            session_file_map: dict[tuple[str, str | None], list[str]] = {}
            for filename in all_files:
                session = self._extract_session_from_filename(filename) or export_path
                date_str = self._extract_date_from_filename(filename)
                session_file_map.setdefault((session, date_str), []).append(filename)

            source_folder = self.to_export_folder
            progress = _ExportProgress(
                getattr(self, "on_progress", None) or (lambda _d: None), export_path,
                all_files, source_folder)
            exported_count = 0
            exported: list[str] = []
            session_results: dict[str, bool] = {}
            hash_counts = {"staging": 0, "export": 0, "changed": 0,
                           "verified": 0, "quarantined": 0, "mismatch": 0}
            verify = bool(self.config.get("export.verify_readback", True))
            readback_mbps = self.config.get("export.verify_readback_mbps", 100)

            for (session, date_str), files in session_file_map.items():
                target = session
                if date_str and session and "/" not in session:
                    target = f"{session}/{date_str}/{self.facade.get_module_name()}"
                session_export_path = self._setup_export(target)
                if not session_export_path:
                    # Primary path failed — try routing to _recovered/ on the share
                    # so files from interrupted sessions aren't silently dropped
                    session_name = session.split("/")[0] if "/" in session else session
                    self.logger.warning(
                        f"Could not set up export path for '{session}'; "
                        f"attempting _recovered/ fallback for {len(files)} file(s)"
                    )
                    session_export_path = self._setup_recovered_export(session_name)
                if not session_export_path:
                    self.logger.error(
                        f"All export paths failed for session '{session}'; "
                        f"skipping {len(files)} file(s)"
                    )
                    session_results[session] = False
                    continue

                self.logger.info(f"Exporting {len(files)} file(s) to {session_export_path}")
                session_ok = True
                digests: dict[str, str] = {}

                for filename in files:
                    filename = pathlib.Path(filename).name
                    source_path      = f"{source_folder}/{filename}"
                    temp_source_path = f"{source_folder}/PENDING_{filename}"
                    temp_dest_path   = f"{session_export_path}/PENDING_{filename}"
                    dest_path        = f"{session_export_path}/{filename}"

                    try:
                        size = os.path.getsize(source_path)
                    except OSError:
                        size = 0
                    copied = 0

                    def on_chunk(n, _p=progress):
                        nonlocal copied
                        copied += n
                        _p.add_bytes(n)

                    progress.start_file(filename)
                    try:
                        os.rename(source_path, temp_source_path)
                    except OSError as e:
                        self.logger.error(f"Failed to stage {filename} for export: {e}")
                        session_ok = False
                        progress.end_file(size, copied)
                        continue

                    try:
                        digest = _copy_with_progress(
                            temp_source_path, temp_dest_path, on_chunk)
                        outcome = self._record_digest(filename, digest, hash_counts)
                        if verify and outcome == "changed":
                            raise _SourceChangedError(digest)
                        digests[filename] = digest
                        with open(temp_dest_path, "rb") as _f:
                            os.fsync(_f.fileno())
                        if verify:
                            # cache=none on the CIFS mount: this read comes
                            # from the server, not our page cache.
                            back = _hash_throttled(temp_dest_path, readback_mbps)
                            if back != digest:
                                raise _ReadbackMismatchError(back)
                            hash_counts["verified"] += 1
                            self.readback_failures.pop(filename, None)
                        os.rename(temp_dest_path, dest_path)
                        os.rename(temp_source_path, source_path)
                        shutil.move(source_path, f"{self.exported_folder}/{filename}")
                        self.logger.info(f"Exported: {dest_path}")
                        exported_count += 1
                        exported.append(filename)
                    except Exception as e:
                        if isinstance(e, _SourceChangedError):
                            hash_counts["quarantined"] += 1
                            self._quarantine(temp_source_path, filename, session,
                                             staged=self.hash_ledger.get(filename),
                                             now=str(e),
                                             share_folder=session_export_path)
                        elif isinstance(e, _ReadbackMismatchError):
                            hash_counts["mismatch"] += 1
                            self._readback_mismatch(filename, session, digest, str(e))
                        else:
                            self.logger.exception(f"Failed to export {filename}: {e}")
                        # Roll back PENDING_ rename so the source file is recoverable
                        try:
                            if os.path.exists(temp_source_path):
                                os.rename(temp_source_path, source_path)
                        except OSError:
                            self.logger.error(f"Could not restore {temp_source_path} after failed export")
                        # Remove any partial NAS copy
                        try:
                            if os.path.exists(temp_dest_path):
                                os.remove(temp_dest_path)
                        except OSError:
                            pass
                        session_ok = False
                    progress.end_file(size, copied)

                try:
                    append_sums(session_export_path, {
                        f: d for f, d in digests.items() if f in exported})
                except Exception as e:                      # noqa: BLE001
                    self.logger.error(
                        f"Could not write {SUMS_NAME} in {session_export_path}: {e}")

                # One session can span several date groups; any failure wins.
                session_results[session] = (
                    session_results.get(session, True) and session_ok)

                # Create export manifest per session if enabled
                if self.config.get("export.manifest_enabled", False):
                    manifest_filename = self._create_export_manifest(
                        files, session_export_path, session, digests=digests)
                    if not manifest_filename:
                        self.logger.error(f"Failed to create export manifest for session '{session}'")

            # Delete locally-moved copies
            if self.config.get("export.delete_on_export", True):
                self._delete_local_files(exported)

            sessions = {sess for sess, _date in session_file_map}
            self.logger.info(
                f"Successfully exported {exported_count} file(s) "
                f"across {len(sessions)} session(s); SHA-256 from staging "
                f"{hash_counts['staging']}, taken at export "
                f"{hash_counts['export']}, changed since staging "
                f"{hash_counts['changed']}; share copy verified "
                f"{hash_counts['verified']}, read-back mismatch "
                f"{hash_counts['mismatch']}, quarantined "
                f"{hash_counts['quarantined']}")

            # The caller (`_run_export`) checks session_results[triggered_session].
            # The loop keys results by _extract_session_from_filename(), which
            # can legitimately differ from triggered_session -- or be the full
            # export_path when extraction fails (it always does for the
            # microphone: filenames say "audiomoth_<id>", module_id says
            # "microphone_<id>"). Fill the triggered key from the REAL outcome,
            # never an unconditional True: that masks a total mount failure as
            # a clean export and lets the controller mark the session done.
            if triggered_session and triggered_session not in session_results:
                session_results[triggered_session] = (
                    exported_count == len(all_files)
                )

            progress.finish()
            return session_results

        except Exception as e:
            self.logger.exception(f"Export error: {e}")
            return {triggered_session: False} if triggered_session else {}

        finally:
            with self._export_lock:
                self.staged_for_export = []
                self.exporting = False


    def _recover_stranded_pending(self, filenames: list[str]) -> list[str]:
        """Rename stranded ``PENDING_<name>`` files in to_export/ back to
        ``<name>`` and return the file list to export.

        ``export_staged`` renames each file ``PENDING_<name>`` while copying
        it; a crash or reboot mid-copy leaves it under that name. Exported
        as-is, its session parses as ``PENDING_<session>``: it lands in a
        stray folder on the share and the controller drops its ``complete``.
        Re-exported under its real name, the copy overwrites the half-written
        ``PENDING_<name>`` stub in the real session folder on its way to
        ``<name>``. If ``<name>`` also exists the two can't be told apart
        safely, so the PENDING_ copy is moved to ``to_export_stranded/``
        (next to to_export/) for manual recovery: left in place, the export of
        ``<name>`` would overwrite it with its own PENDING_ rename.
        """
        result = []
        names = set(filenames)
        held: set[str] = set()  # originals whose stranded copy couldn't move
        for filename in filenames:
            if not filename.startswith("PENDING_"):
                result.append(filename)
                continue
            original = filename[len("PENDING_"):]
            if not original or original in names:
                if not self._set_aside_stranded(filename):
                    held.add(original)
                continue
            try:
                os.rename(os.path.join(self.to_export_folder, filename),
                          os.path.join(self.to_export_folder, original))
            except OSError as e:
                self.logger.error(f"Could not recover stranded {filename}: {e}")
                continue
            self.logger.warning(
                f"Recovered {filename} (export interrupted); "
                f"re-exporting as {original}")
            names.add(original)
            result.append(original)
        return [f for f in result if f not in held]

    def _set_aside_stranded(self, filename: str) -> bool:
        folder = f"{self.to_export_folder.rstrip('/')}_stranded"
        try:
            os.makedirs(folder, exist_ok=True)
            dest = os.path.join(folder, filename)
            if os.path.exists(dest):
                dest = f"{dest}.{int(time.time())}"
            os.rename(os.path.join(self.to_export_folder, filename), dest)
        except OSError as e:
            self.logger.error(
                f"Could not set aside stranded {filename}: {e}; holding both "
                f"copies back from export")
            return False
        self.logger.error(
            f"Stranded {filename} in to_export/ but the unprefixed file also "
            f"exists; moved it to {dest} for manual recovery")
        return True

    def _delete_local_files(self, files: list) -> None:
        deleted_count = 0
        if len(files) == 0:
            # Normal no-op: nothing exported this pass (e.g. share was
            # unreachable), so there is nothing to clean up locally.
            self.logger.debug("No exported files to delete this pass")
            return
        for filename in files:
            try:
                if os.path.exists(f"{self.exported_folder}/{filename}"):
                    os.remove(f"{self.exported_folder}/{filename}")
                    deleted_count += 1
                self.hash_ledger.remove(filename)
            except Exception as e:
                self.logger.error(f"Error exporting {filename}: {e}")
        self.logger.info(f"Deleted {deleted_count} files")


    def _create_export_path(self, export_path: str) -> bool:
        """Create the path for files to be exported to, which is the share mount point and the current export folder filename."""
        try:
            os.makedirs(export_path, exist_ok=True)
            return True
        except Exception as e:
            self.logger.error(f"Error creating export path: {e}")
            return False


    def stage_file_for_export(self, filename: str) -> bool:
        """Take a filename and stage it for export"""
        current_path = os.path.abspath(filename)
        path = pathlib.Path(current_path)
        filename = path.name
        destination_path = f"{self.to_export_folder}/{filename}"
        try:
            self.logger.info(f"Moving {filename}, from {current_path} to {destination_path}")
            shutil.move(current_path, destination_path)
            self.hasher.submit(destination_path)
            return True
        except Exception as e:
            self.logger.exception(f"Error moving {filename} to {destination_path}: {e}")


    def add_session_file(self, filename: str) -> bool:
        """Register a file as part of the current session.

        The file does not need to exist yet — video files are created by the
        encoder on the first frame, so they are not on disk at registration time.
        Existence is checked at export time by stage_file_for_export.
        """
        abspath = os.path.abspath(filename)
        self.session_files.append(abspath)
        # Was two INFO lines per call, the second re-dumping the whole (growing)
        # list — O(n^2) journal text over a long session. One line, count only.
        self.logger.info(
            f"Registered session file {os.path.basename(abspath)} "
            f"({len(self.session_files)} total)"
        )
        return True


    def set_session_name(self, session_name: str) -> bool:
        """Take a foldername e.g. habitat6_cohortA2/140126/, set it and create it."""
        safe_folder_name = "".join(c for c in session_name if c.isalnum() or c in (' ', '-', '_')).rstrip()
        safe_folder_name = safe_folder_name.replace(' ', '_')
        self.session_name = safe_folder_name


    def clear_session_files(self) -> None:
        self.session_files = []


    def clear_staged_for_export(self) -> None:
        self.staged_for_export = []


    def when_recording_starts(self) -> bool:
        """To be called by recording object when a new recording session starts.

        The config file will be exported (as it is expected not to change during recording) and session/staged for export files will be cleared.
        """
        self.logger.info("export object received notification that new recording has started.")
        self.clear_session_files()
        self.clear_staged_for_export()
        self._export_config_file()


    def _format_export_path(self, export_path: str):
        """Build the full export path: mount_point/session_name/date/module_name/

        If export_path already contains slashes it is treated as a full relative
        path (session/date/module) produced by recording.py and only the mount
        point is prepended.  A bare session name (no slashes) has the current
        date and module name appended as before.
        """
        if '/' in export_path:
            return os.path.join(self.mount_point, export_path)
        date_str = self.facade.get_utc_date(time.time())
        module_name = self.facade.get_module_name()
        return os.path.join(self.mount_point, export_path, date_str, module_name)


    def _export_config_file(self) -> bool:
        """Write the config this recording runs with to the session folder as
        config.json: the module's live config (Config.get_all(), so a setting
        changed but not saved to disk is included), secrets redacted, plus
        `_exported_at` (ISO UTC). Was a copy of active_config.json from disk,
        which missed unsaved settings and kept the source's mtime (2026-05-01
        APA sessions carried a weeks-old shock zone). Once per session."""
        try:
            export_path = self.facade.get_current_session_name()
            export_path = self._setup_export(export_path)
            if not export_path:
                return False

            dest_path = os.path.join(export_path, "config.json")
            if os.path.exists(dest_path):
                self.logger.info("Config already exported for this session; skipping")
                return True

            snapshot = sanitise_config(self.config.get_all())
            snapshot["_exported_at"] = datetime.datetime.now(
                datetime.UTC).isoformat(timespec="seconds")
            text = json.dumps(snapshot, indent=4, default=str)
            with open(dest_path, "w") as f:
                f.write(text)
            self.logger.info(f"Exported running config: {dest_path}")
            return True

        except Exception as e:
            self.logger.error(f"Error exporting config file: {e}")
            return False


    def _record_digest(self, filename: str, digest: str, counts: dict) -> str:
        """Check the copy's hash against the one taken at staging; a missing
        entry is filled. Returns "staging", "export" or "changed"."""
        staged = self.hash_ledger.get(filename)
        if staged is None:
            counts["export"] += 1
            self.logger.info(f"{filename}: no SHA-256 from staging; "
                             f"hashed at export")
            try:
                self.hash_ledger.put(filename, digest)
            except OSError as e:
                self.logger.warning(f"Could not store the hash of {filename}: {e}")
            return "export"
        if staged != digest:
            counts["changed"] += 1
            self.logger.error(
                f"{filename} changed on the local disk since it was staged "
                f"(SHA-256 {staged[:12]}... then, {digest[:12]}... now)")
            return "changed"
        counts["staging"] += 1
        return "staging"

    @property
    def readback_failures(self) -> dict[str, int]:
        """filename -> consecutive read-back mismatches (reset on a match).
        Lazy, like hash_ledger: tests build Export via __new__."""
        return self.__dict__.setdefault("_readback_failures", {})

    @property
    def quarantine_folder(self) -> str:
        return f'{self.config.get("recording.recording_folder")}/quarantine'

    def _quarantine(self, path: str, filename: str, session, staged, now,
                    share_folder: str | None = None) -> None:
        """Hold back a file that changed since staging: neither copy can be
        trusted to be what was recorded, so it is not exported or deleted.
        The ledger keeps the staging hash; the module's folder on the share
        lists it in QUARANTINED.json, so checking the share alone sees it."""
        os.makedirs(self.quarantine_folder, exist_ok=True)
        dest = os.path.join(self.quarantine_folder, filename)
        if os.path.exists(dest):
            dest = f"{dest}.{int(time.time())}"
        os.rename(path, dest)
        self.logger.error(f"Quarantined {filename} in {dest}: not exported")
        if share_folder:
            try:
                add_quarantined(share_folder, filename, {
                    "staged_sha256": staged, "now_sha256": now,
                    "reason": "source_changed", "held_in": dest,
                    "module": self.facade.get_module_name(),
                    "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())})
            except Exception as e:                          # noqa: BLE001
                self.logger.error(
                    f"Could not list {filename} in {QUARANTINE_NAME}: {e}")
        self._send_integrity_fault(
            filename, session, "source_changed", 1,
            f"{filename} changed on the module's disk after it was recorded "
            f"(SHA-256 {str(staged)[:12]}... at staging, {now[:12]}... now). "
            f"Held in {dest}, not exported.")

    def _readback_mismatch(self, filename, session, sent, back) -> None:
        n = self.readback_failures.get(filename, 0) + 1
        self.readback_failures[filename] = n
        limit = int(self.config.get("export.verify_max_retries", 3))
        self.logger.error(
            f"{filename}: the share copy reads back as {back[:12]}..., "
            f"{sent[:12]}... was sent (mismatch {n}); share copy removed, "
            f"local file kept for the next export")
        if n == limit:
            self._send_integrity_fault(
                filename, session, "readback_mismatch", n,
                f"{filename}: the copy on the share did not match the "
                f"recording {n} times in a row. The module keeps its copy and "
                f"keeps retrying; check the share's disk and network.")

    def _send_integrity_fault(self, filename, session, kind, attempts, message):
        send = getattr(self, "on_integrity_fault", None)
        if send is None:
            return
        try:
            send({"filename": filename, "session": session, "kind": kind,
                  "attempts": attempts, "message": message})
        except Exception:  # noqa: BLE001 -- reporting must never break an export
            self.logger.exception("Could not report an export integrity fault")

    def _create_export_manifest(self, files_to_export: list, export_folder: str,
                                session_name: str = None,
                                digests: dict | None = None) -> str:
        """Create an export manifest file listing all files to be exported

        Args:
            files_to_export: List of filenames that will be exported
            destination: Where the files will be exported to (string or enum)
            export_folder: Path to the folder where files will be exported
            session_name: Optional session_name for the export

        Returns:
            str: Name of the created manifest file
        """
        try:
            manifest_timestamp = timestamps.stamp()
            manifest_filename = f"export_manifest_{manifest_timestamp}.txt"
            manifest_path = os.path.join(export_folder, manifest_filename)

            with open(manifest_path, 'w') as f:
                f.write(f"Export Manifest - {manifest_timestamp}\n")
                f.write(f"Module ID: {self.module_id}\n")
                f.write(f"Destination: //{self.samba_share_ip}/{self.samba_share_path}\n")
                f.write(f"Export Folder: {os.path.basename(export_folder)}\n")
                if session_name:
                    f.write(f"session_name: {session_name}\n")
                f.write("Files to be exported:\n")
                for file in files_to_export:
                    f.write(f"- {file}\n")
                    if digests and digests.get(os.path.basename(file)):
                        f.write(f"  SHA-256: {digests[os.path.basename(file)]}\n")
                    # Add file size and modification time from source
                    file_path = os.path.join(self.facade.get_recording_folder(), file)
                    if os.path.exists(file_path):
                        stat = os.stat(file_path)
                        size_mb = stat.st_size / (1024 * 1024)  # Convert to MB
                        mod_time = timestamps.iso(timestamps.from_epoch(stat.st_mtime))
                        f.write(f"  Size: {size_mb:.2f} MB\n")
                        f.write(f"  Modified: {mod_time}\n")

            self.logger.info(f"Created export manifest: {manifest_filename}")
            return manifest_filename

        except Exception as e:
            self.logger.error(f"Failed to create export manifest: {e}")
            return None


    """Samba Methods"""
    def _update_samba_settings(self):
        """Check for updated samba settings from config"""
        old_samba_ip = self.samba_share_ip

        self.samba_share_ip = self.config.get("export.share_ip")
        self.samba_share_path = self.config.get("export.share_path", "controller_share")
        self.samba_share_username = self.config.get("export.share_username", "saviour_module")
        self.samba_share_password = self.config.get("export.share_password", "")

        # If IP has changed, reconfigure traffic control rules
        if self.samba_share_ip != old_samba_ip:
            self._clear_traffic_control_filter()
            self._apply_traffic_control_filter()


    def _samba_settings_changed(self):
        self.samba_share_ip = self.config.get("export.share_ip")
        self.samba_share_path = self.config.get("export.share_path", "controller_share")
        self.samba_share_username = self.config.get("export.share_username", "saviour_module")
        self.samba_share_password = self.config.get("export.share_password", "")
        self._clear_traffic_control_filter()
        self._apply_traffic_control_filter()


    def _clear_traffic_control_filter(self):
        if not self.shape_traffic:
            return
        self.logger.info("Clearing traffic control filters")
        try:
            # Check if the qdisc exists
            check_cmd = ["sudo", "tc", "qdisc", "show", "dev", "eth0"]
            check_result = subprocess.run(check_cmd, check=True, text=True, capture_output=True)

            if "htb" in check_result.stdout:
                # Proceed to delete the qdisc if it exists
                cmd = [
                    "sudo", "tc", "qdisc", "del",
                    "dev", "eth0",
                    "root"
                ]
                self._run_shell_command(cmd)
                self.logger.info("Traffic control filters cleared successfully")
            else:
                self.logger.info("No traffic control filters found; nothing to clear")

        except Exception as e:
            self.logger.error(f"Unexpected error: {e}")


    def _run_shell_command(self, cmd: list) -> bool:
        """Run *cmd*, logging stdout/stderr. Returns True on exit 0, False otherwise
        (including if the binary is missing) so callers can react to a failure
        rather than silently continuing."""
        try:
            result = subprocess.run(cmd, check=True, text=True, capture_output=True)
            self.logger.info(f"Command succeeded: {result.stdout}")
            return True
        except subprocess.CalledProcessError as e:
            self.logger.error(f"Command failed ({' '.join(cmd)}): {e.stderr.strip()}")
            return False
        except (FileNotFoundError, OSError) as e:
            self.logger.error(f"Command could not be run ({' '.join(cmd)}): {e}")
            return False


    def _apply_traffic_control_filter(self) -> bool:
        """(Re)build the egress HTB qdisc/class/filter that rate-limits Samba
        export traffic to the share on port 445.

        Returns True only if the rate-limiting class AND the classifying filter
        both applied. The root qdisc `add` is allowed to fail benignly (it
        already exists if a prior _clear_traffic_control_filter() didn't run) as
        long as the class/filter then succeed. On failure, self.tc_last_error is
        set and logged loudly -- otherwise a config push that changed the rate
        would report a successful save while the OS-level shaping never changed.
        """
        if not self.shape_traffic:
            self.tc_last_error = None
            return True
        self.logger.info(f"Applying new traffic control filter for {self.samba_share_ip} on samba port 445")

        if not self.samba_share_ip:
            self.tc_last_error = "no share IP configured — traffic shaping not applied"
            self.logger.warning(self.tc_last_error)
            return False

        add_qdisc_cmd = [
            "sudo", "tc", "qdisc", "add",
            "dev", "eth0",
            "root", # Create the root level queueing discipling
            "handle", "1:0",  # Create new queueing discipline with handle 1:0
            "htb", # Hierarchical token bucket
            "default", "10" # Default class for packets that don't match any criteria
        ]
        # Non-fatal: a leftover root qdisc from a prior run means the class/filter
        # below still land on it. _clear_traffic_control_filter() normally removes
        # it first on the reconfigure path.
        self._run_shell_command(add_qdisc_cmd)

        max_bitrate_mb = self.config.get("export.max_bitrate_mb", 100)
        max_burst_kb = self.config.get("export.max_burst_kb", 30)
        add_class_cmd = [
            "sudo", "tc", "class", "add",
            "dev", "eth0",
            "parent", "1:0",  # Apply to parent queueing discipline with handle 1:0 (root)
            "classid", "1:1",  # Create new class with handle 1:1
            "htb", # Hierarchical token bucket
            "rate", f"{max_bitrate_mb}mbit",
            "burst", f"{max_burst_kb}k"
        ]
        class_ok = self._run_shell_command(add_class_cmd)

        add_filter_cmd = [
            "sudo", "tc", "filter", "add",
            "dev", "eth0",
            "protocol", "ip",
            "parent", "1:0", # Apply to parent queueing discipline with handle 1:0 (root)
            "u32", # Use u32 packet classifier
            "match", "ip", "dst", self.samba_share_ip,
            "match", "ip", "dport", "445",
            "0xffff", # Bitmask for header - match exactly on port 445
            "flowid", "1:1" # Direct matching traffic to the class with identifier 1:1 (the one that rate limits traffic)
        ]
        filter_ok = self._run_shell_command(add_filter_cmd)

        if class_ok and filter_ok:
            self.tc_last_error = None
            self.logger.info(
                f"Export traffic shaping active: {max_bitrate_mb} mbit to "
                f"{self.samba_share_ip}:445"
            )
            return True

        self.tc_last_error = (
            f"tc failed (class_ok={class_ok}, filter_ok={filter_ok}) — export "
            f"bandwidth to {self.samba_share_ip} is NOT rate-limited"
        )
        self.logger.error(self.tc_last_error)
        return False

    _MOUNT_MAX_ATTEMPTS = 3
    _MOUNT_RETRY_DELAY_S = 2.0
    _MOUNT_TIMEOUT_S = 30

    def _is_mounted(self) -> bool:
        """True if anything is mounted at self.mount_point, including a dead
        CIFS mount. os.path.ismount() stats the path, which fails against a
        gone server and reports False; trusting it alone stacked a fresh mount
        on top of the dead one, which then retried its login every 2 s for good
        (desk fleet, 2026-10-02, after the controller was replaced). The
        kernel's mount table still lists a dead mount."""
        if os.path.ismount(self.mount_point):
            return True
        target = os.path.realpath(self.mount_point)
        try:
            with open("/proc/self/mounts") as f:
                for line in f:
                    fields = line.split()
                    if len(fields) > 1 and (fields[1].replace("\\040", " ")
                                            == target):
                        return True
        except OSError:
            pass
        return False

    def _mount_is_usable(self) -> bool:
        """True only if the mount point is mounted AND a file can be created
        and removed under it -- i.e. the share is really reachable and
        writable, not a stale handle to a gone server."""
        if not self._is_mounted():
            return False
        probe = os.path.join(self.mount_point, f".export_probe_{os.getpid()}")
        try:
            with open(probe, "w") as f:
                f.write("ok")
            os.remove(probe)
            return True
        except OSError as e:
            self.logger.warning(
                f"Existing mount at {self.mount_point} is not usable: {e}")
            return False

    def _mount_share(self) -> bool:
        """Ensure the Samba share is mounted and writable at self.mount_point.

        A healthy existing mount is reused as-is -- tearing it down first turns
        a transient `umount: target is busy` (under load) into a total export
        failure. Only a dead/stale mount is replaced, and a failed umount there
        is non-fatal.
        """
        try:
            self._update_samba_settings()

            if self._mount_is_usable():
                self.logger.info(f"Reusing existing mount at {self.mount_point}")
                return True

            self.logger.info(
                f"Attempting to mount share: //{self.samba_share_ip}/{self.samba_share_path} "
                f"as user {self.samba_share_username}"
            )

            if self._is_mounted():
                self.logger.info(
                    f"Existing mount at {self.mount_point} is stale; replacing it")
                for umount_cmd in (['sudo', 'umount', self.mount_point],
                                   ['sudo', 'umount', '-l', self.mount_point]):
                    try:
                        r = subprocess.run(
                            umount_cmd, capture_output=True, text=True,
                            timeout=self._MOUNT_TIMEOUT_S,
                        )
                        if r.returncode == 0:
                            break
                        self.logger.warning(
                            f"{' '.join(umount_cmd)} failed: {r.stderr.strip()}")
                    except subprocess.TimeoutExpired:
                        self.logger.warning(f"{' '.join(umount_cmd)} timed out")

            mount_cmd = cifs_mount_cmd(
                self.samba_share_ip, self.samba_share_path, self.mount_point,
                self.samba_share_username, self.samba_share_password, "export")

            for attempt in range(1, self._MOUNT_MAX_ATTEMPTS + 1):
                try:
                    result = subprocess.run(
                        mount_cmd, capture_output=True, text=True,
                        timeout=self._MOUNT_TIMEOUT_S,
                    )
                    if result.returncode == 0:
                        self.logger.info(f"Successfully mounted controller share at {self.mount_point}")
                        return True
                    self.logger.warning(
                        f"Mount attempt {attempt}/{self._MOUNT_MAX_ATTEMPTS} failed: "
                        f"{result.stderr.strip()}"
                    )
                except subprocess.TimeoutExpired:
                    self.logger.warning(
                        f"Mount attempt {attempt}/{self._MOUNT_MAX_ATTEMPTS} timed out "
                        f"after {self._MOUNT_TIMEOUT_S}s"
                    )
                if attempt < self._MOUNT_MAX_ATTEMPTS:
                    time.sleep(self._MOUNT_RETRY_DELAY_S)

            # A fresh mount failed -- but if the (stale-looking) existing mount
            # actually works now, use it rather than failing the export.
            if self._mount_is_usable():
                self.logger.warning(
                    "Fresh mount failed but the existing mount is usable; proceeding")
                return True
            self.logger.error(
                f"Failed to mount //{self.samba_share_ip}/{self.samba_share_path} "
                f"after {self._MOUNT_MAX_ATTEMPTS} attempts"
            )
            return False

        except Exception as e:
            self.logger.warning(f"Error mounting share: {e}")
            try:
                if self._mount_is_usable():
                    self.logger.warning(
                        "Mount raised, but the existing mount is usable; proceeding")
                    return True
            except Exception:
                pass
            return False


