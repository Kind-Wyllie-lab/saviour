#!/usr/bin/env python3
"""
Controller Export Queue

Manages controller-led, staggered file export across modules.

When a module finishes a recording segment it signals export_ready to the
controller rather than exporting immediately.  This queue receives those
signals, holds pending exports, and dispatches start_export commands to
modules one at a time (up to max_concurrent at once), waiting for an
export_complete or export_failed acknowledgement before sending the next.

Queue state is persisted to QUEUE_FILE so in-progress and pending exports
survive a controller restart.  On startup, any entries that were mid-flight
(active) when the controller went down are re-queued from attempt 1; pending
entries keep their attempt count.

Configurable via controller config key:
    export.max_concurrent_exports  (default: 1)

    Default lowered from 2 to 1 (2026-08-28): on a multi-switch habitat where
    modules sit several hops from the PTP grandmaster, two concurrent
    ~250 MB CIFS transfers over a shared, non-PTP-aware trunk at each hourly
    segment rotation delayed PTP event packets enough to push far-side
    modules over threshold. One in-flight transfer at a time (paired with the
    lower per-module export.max_bitrate_mb) keeps the burst off the PTP path.
    Raise it back to 2+ on a flat/transparent-clock network where the trunk
    isn't the bottleneck.

Author: Andrew SG
"""

import json
import logging
import os
import threading
import time

QUEUE_FILE = "/var/lib/saviour/controller/export_queue.json"


class ExportQueue:
    MAX_RETRIES = 3
    # Wait before attempt 2, 3, ... A share problem lasting more than a
    # moment (a NAS restart, a permissions slip) used to burn all three
    # attempts within one second and leave the files on the module until
    # someone pressed Retry Export (desk fleet 2026-12-16).
    RETRY_DELAYS_S = (30, 120)

    def __init__(self, config):
        self.logger = logging.getLogger(__name__)
        self.config = config
        self._lock = threading.Lock()
        self._queue = []          # list of (module_id, export_path, attempt)
        self._active = set()      # module_ids currently exporting
        # Tracks (export_path, attempt, dispatch_time) for each active module
        # so we can re-enqueue on failure and detect stale dispatches.
        self._active_meta: dict = {}
        # module_id -> export_path for an export_ready that arrived while that
        # module's export was already running. The running export_staged has
        # already listed to_export/, so files staged since (e.g. the final
        # segment + journal at session stop) need one more pass. Not
        # persisted: an active entry is re-queued on restart anyway.
        self._rerun: dict = {}
        # module_id -> latest export_progress from the module (files / bytes
        # done) while its export is active. Not persisted.
        self._progress: dict = {}
        # module_id -> {"bytes", "files"} staged, from its latest export_ready,
        # so a queued module's size is known before it starts. Not persisted.
        self._staged: dict = {}
        # session -> bytes landed on the share in the current "wave" (the run
        # of exports since the session last had nothing active/queued), for
        # the session page's overall bar. Not persisted.
        self._wave_done: dict = {}
        # module_id -> (export_path, attempt, due_at): a failed export waiting
        # out RETRY_DELAYS_S before it is queued again.
        self._waiting: dict = {}

    # How long (seconds) a dispatched start_export may go unanswered before
    # we assume the module missed it and re-dispatch on the next export_ready.
    _STALE_DISPATCH_SECS = 900  # 15 minutes

    @property
    def _max_concurrent(self) -> int:
        return self.config.get("export.max_concurrent_exports", 1)

    # -----------------------------------------------------------------------
    # Lifecycle
    # -----------------------------------------------------------------------

    def start(self) -> None:
        """Load persisted queue and dispatch any waiting entries.

        Call after self.facade has been set (i.e. from controller.start()).
        """
        with self._lock:
            self._load()
            if self._queue:
                self.logger.info(
                    f"Resuming {len(self._queue)} export(s) carried over from previous run"
                )
                self._dispatch_next()

    # -----------------------------------------------------------------------
    # Public API
    # -----------------------------------------------------------------------

    def enqueue(self, module_id: str, export_path: str) -> bool:
        """Add a module to the export queue and dispatch if capacity allows.

        Deduplicates: if the module is already queued the signal is dropped —
        the queued export_staged will pick up ALL files in to_export/. If the
        module is actively exporting, the running pass has already listed
        to_export/, so one follow-up run is scheduled for when it completes
        (found 2026-10-02: a stop landing 2 s into a rotation export left the
        final segment on the module while the session reported complete).

        Returns True if this signal actually queued a new attempt, False if
        it was dropped as a duplicate. Callers (facade.enqueue_export) use
        this to decide whether to count a new "pending" export — counting
        every signal regardless of dedup meant a module producing several
        export_ready signals close together (e.g. habitat_camera closing
        multiple clips) inflated pending_exports on every duplicate signal,
        with no matching decrement ever coming for the ones that got
        dropped here rather than actually dispatched. Confirmed live: a
        session's pending_exports count got permanently stuck above zero
        despite every file genuinely reaching the share.
        """
        with self._lock:
            if module_id in self._active:
                meta = self._active_meta.get(module_id)
                if meta:
                    _, _, dispatch_time = meta
                    if time.time() - dispatch_time > self._STALE_DISPATCH_SECS:
                        self.logger.warning(
                            f"start_export to {module_id} unanswered for "
                            f">{self._STALE_DISPATCH_SECS // 60} min — "
                            f"assuming dropped; clearing and re-dispatching"
                        )
                        self._active.discard(module_id)
                        self._active_meta.pop(module_id, None)
                        # fall through to normal enqueue below
                    else:
                        return self._schedule_rerun(module_id, export_path)
                else:
                    return self._schedule_rerun(module_id, export_path)
            if any(mid == module_id for mid, _, _ in self._queue):
                self.logger.debug(
                    f"Export already queued for {module_id} — ignoring duplicate signal"
                )
                return False
            self._queue.append((module_id, export_path, 1))
            self.logger.info(
                f"Export queued for {module_id} → {export_path}. "
                f"Queue depth: {len(self._queue)}, active: {len(self._active)}"
            )
            self._dispatch_next()
            self._save()
            return True

    def _schedule_rerun(self, module_id: str, export_path: str) -> bool:
        """Must be called while self._lock is held. True only for the signal
        that schedules the follow-up (it gets its own complete/failed later)."""
        if module_id in self._rerun:
            self.logger.debug(
                f"Follow-up export already scheduled for {module_id} — ignoring")
            return False
        self._rerun[module_id] = export_path
        self.logger.info(
            f"Export already active for {module_id} — will run again when it "
            f"completes to pick up newly staged files ({export_path})")
        return True

    def _queue_rerun(self, module_id: str) -> None:
        """Must be called while self._lock is held."""
        export_path = self._rerun.pop(module_id, None)
        if export_path is not None:
            self._queue.append((module_id, export_path, 1))
            self.logger.info(
                f"Queued follow-up export for {module_id} → {export_path}")

    def module_back_online(self, module_id: str) -> None:
        """Re-dispatch an export the module never answered before it dropped.

        A start_export sent just before a module reboots dies with the old
        process but stays "active" here; without a re-dispatch, later
        export_ready signals queue behind it or are dropped as duplicates and
        pending_exports never balances. A module that is in fact still
        exporting (a network blip, not a reboot) answers "Already exporting"
        and its running pass completes the entry as before."""
        with self._lock:
            meta = self._active_meta.get(module_id)
            if meta is None:
                return
            export_path, attempt, *_ = meta
            self._active.discard(module_id)
            self._active_meta.pop(module_id, None)
            self._progress.pop(module_id, None)
            self._queue.insert(0, (module_id, export_path, attempt))
            self.logger.warning(
                f"{module_id} back online with an unanswered start_export -- "
                f"re-dispatching {export_path}")
            self._dispatch_next()
            self._save()

    def note_staged(self, module_id: str, bytes_total, file_count=None) -> None:
        """Remember how much a module has staged (from its export_ready)."""
        if bytes_total is None:
            return
        with self._lock:
            self._staged[module_id] = {"bytes": int(bytes_total),
                                       "files": file_count}

    def _end_finished_waves(self) -> None:
        """Must be called while self._lock is held: forget the landed-bytes
        tally of sessions with nothing active, queued or due to re-run."""
        live = {self._session_of(m[0]) for m in self._active_meta.values()}
        live |= {self._session_of(p) for _m, p, _a in self._queue}
        live |= {self._session_of(p) for p in self._rerun.values()}
        for session in list(self._wave_done):
            if session not in live:
                del self._wave_done[session]

    @staticmethod
    def _session_of(path: str) -> str:
        return (path or "").split("/", 1)[0]

    def update_progress(self, module_id: str, progress: dict) -> None:
        """Record a module's latest export_progress (files / bytes done)."""
        keys = ("files_total", "files_done", "bytes_total", "bytes_done",
                "current_file", "export_path")
        with self._lock:
            if module_id in self._active:
                self._progress[module_id] = {
                    **{k: progress.get(k) for k in keys}, "updated": time.time()}

    def snapshot(self) -> dict:
        """What's exporting now and what's waiting, for the session page:
        `active` (with the module's latest progress) and `queued` (with its
        position), each entry tagged with the session it belongs to."""
        session_of = self._session_of

        def staged(mid):
            return (self._staged.get(mid) or {}).get("bytes")

        with self._lock:
            active = [
                {"module_id": mid, "export_path": meta[0],
                 "session": session_of(meta[0]), "attempt": meta[1],
                 "since": meta[2] if len(meta) > 2 else None,
                 "progress": self._progress.get(mid),
                 "staged_bytes": staged(mid)}
                for mid, meta in self._active_meta.items()
            ]
            queued = [
                {"module_id": mid, "export_path": path,
                 "session": session_of(path), "attempt": attempt,
                 "position": i + 1, "staged_bytes": staged(mid)}
                for i, (mid, path, attempt) in enumerate(self._queue)
            ]
            rerun = [{"module_id": mid, "session": session_of(path),
                      "staged_bytes": staged(mid)}
                     for mid, path in self._rerun.items()]
            waves = {s: {"bytes_done": b} for s, b in self._wave_done.items()}
            waiting = [{"module_id": mid, "export_path": path,
                        "session": session_of(path), "attempt": attempt,
                        "retry_at": due, "staged_bytes": staged(mid)}
                       for mid, (path, attempt, due) in self._waiting.items()]
        return {"active": active, "queued": queued, "rerun": rerun,
                "waiting": waiting,
                "waves": waves, "max_concurrent": self._max_concurrent}

    def on_export_complete(self, module_id: str) -> None:
        """Call when a module reports export_complete."""
        with self._lock:
            self._active.discard(module_id)
            progress = self._progress.pop(module_id, None) or {}
            staged = self._staged.pop(module_id, None) or {}
            meta = self._active_meta.pop(module_id, None)
            if meta:
                landed = progress.get("bytes_total") or staged.get("bytes") or 0
                session = self._session_of(meta[0])
                self._wave_done[session] = self._wave_done.get(session, 0) + landed
            self._queue_rerun(module_id)
            # Wall-clock the dispatch took — the concrete number needed to
            # confirm/deny export-burst contention on the shared trunk after
            # a segment rotation (see the PTP network-topology notes).
            took = ""
            if meta and len(meta) >= 3:
                took = f" in {time.time() - meta[2]:.0f}s"
            self.logger.info(
                f"Export complete for {module_id}{took}. "
                f"Queue depth: {len(self._queue)}, active: {len(self._active)}"
            )
            self._dispatch_next()
            self._end_finished_waves()
            self._save()

    def on_export_failed(self, module_id: str) -> bool:
        """Call when a module reports export_failed.

        Re-enqueues the export up to MAX_RETRIES times before giving up,
        so a transient NAS outage does not silently lose data.

        Returns True if this was a *final* failure (retries exhausted, or no
        retry metadata was held for this module) — callers use this to know
        whether the export is truly done-with-loss rather than still pending
        a retry.
        """
        with self._lock:
            self._active.discard(module_id)
            self._progress.pop(module_id, None)
            meta = self._active_meta.pop(module_id, None)
            is_final = True
            if meta:
                export_path, attempt, *rest = meta
                took = f" after {time.time() - rest[0]:.0f}s" if rest else ""
                if attempt < self.MAX_RETRIES:
                    delays = self.RETRY_DELAYS_S or (0,)
                    delay = delays[min(attempt - 1, len(delays) - 1)]
                    self.logger.warning(
                        f"Export failed for {module_id}{took} (attempt {attempt}/{self.MAX_RETRIES}) "
                        f"— retrying in {delay:.0f}s. Queue depth: {len(self._queue)}"
                    )
                    if delay > 0:
                        self._waiting[module_id] = (export_path, attempt + 1,
                                                    time.time() + delay)
                        timer = threading.Timer(delay, self._release_retry,
                                                args=(module_id,))
                        timer.daemon = True
                        timer.start()
                    else:
                        self._queue.append((module_id, export_path, attempt + 1))
                    is_final = False
                else:
                    self.logger.error(
                        f"Export failed for {module_id}{took} after {self.MAX_RETRIES} attempts "
                        f"— giving up on {export_path}"
                    )
                    # A retry above carries the follow-up flag to its own
                    # completion; giving up must still run the follow-up.
                    self._queue_rerun(module_id)
            else:
                self.logger.warning(
                    f"Export failed for {module_id} (no retry metadata). "
                    f"Queue depth: {len(self._queue)}, active: {len(self._active)}"
                )
                self._queue_rerun(module_id)
            if is_final:
                self._staged.pop(module_id, None)
            self._dispatch_next()
            self._end_finished_waves()
            self._save()
            return is_final

    # -----------------------------------------------------------------------
    # Internal
    # -----------------------------------------------------------------------

    def _release_retry(self, module_id: str) -> None:
        """A waiting retry's delay is over: queue it, unless the module is
        already exporting or queued again (a newer export_ready), whose pass
        sweeps the same to_export/ folder anyway."""
        with self._lock:
            entry = self._waiting.pop(module_id, None)
            if entry is None:
                return
            export_path, attempt, _due = entry
            if module_id in self._active or any(
                    mid == module_id for mid, *_ in self._queue):
                self.logger.info(
                    f"Retry for {module_id} dropped: already exporting/queued")
                return
            self._queue.append((module_id, export_path, attempt))
            self._dispatch_next()
            self._save()
        facade = getattr(self, "facade", None)
        if facade is not None:
            try:
                facade.export_queue_changed()
            except Exception:  # noqa: BLE001 -- display only
                pass

    def _dispatch_next(self) -> None:
        """Dispatch as many queued exports as concurrency allows.

        Must be called while self._lock is held.
        """
        while self._queue and len(self._active) < self._max_concurrent:
            module_id, export_path, attempt = self._queue.pop(0)
            self._active.add(module_id)
            self._active_meta[module_id] = (export_path, attempt, time.time())
            self.logger.info(
                f"Dispatching start_export to {module_id} → {export_path} "
                f"(attempt {attempt}/{self.MAX_RETRIES})"
            )
            self.facade.send_command(
                module_id, "start_export", {"export_path": export_path}
            )

    def _save(self) -> None:
        """Persist current queue state to disk atomically.

        Must be called while self._lock is held.  Active entries are saved
        alongside pending ones so they can be re-queued on the next startup
        if the controller goes down before their ack arrives.
        """
        try:
            data = {
                # A waiting retry is saved as queued: after a controller
                # restart it simply goes now.
                "queue": [
                    {"module_id": mid, "export_path": path, "attempt": attempt}
                    for mid, path, attempt in self._queue
                ] + [
                    {"module_id": mid, "export_path": path, "attempt": attempt}
                    for mid, (path, attempt, _due) in self._waiting.items()
                ],
                "active": [
                    {"module_id": mid, "export_path": path, "attempt": attempt}
                    for mid, (path, attempt, *_) in self._active_meta.items()
                ],
            }
            os.makedirs(os.path.dirname(QUEUE_FILE), exist_ok=True)
            tmp = QUEUE_FILE + ".tmp"
            with open(tmp, "w") as f:
                json.dump(data, f, indent=2)
            os.replace(tmp, QUEUE_FILE)
        except Exception as e:
            self.logger.warning(f"Failed to persist export queue: {e}")

    def _load(self) -> None:
        """Restore queue from disk.

        Must be called while self._lock is held.  Active entries from the
        previous run are re-queued (attempt preserved) since we cannot know
        whether the module completed the export before the controller went down.
        """
        if not os.path.exists(QUEUE_FILE):
            return
        try:
            with open(QUEUE_FILE) as f:
                data = json.load(f)
            restored = 0
            for entry in data.get("queue", []):
                self._queue.append((
                    entry["module_id"], entry["export_path"], entry["attempt"]
                ))
                restored += 1
            for entry in data.get("active", []):
                self._queue.append((
                    entry["module_id"], entry["export_path"], entry["attempt"]
                ))
                restored += 1
            if restored:
                self.logger.info(
                    f"Restored {restored} export queue entr{'y' if restored == 1 else 'ies'} "
                    f"from {QUEUE_FILE}"
                )
        except Exception as e:
            self.logger.warning(f"Failed to load persisted export queue: {e}")
