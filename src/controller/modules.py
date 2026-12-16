#!/usr/bin/env python3
"""
Controller Module State Manager

Responsible for tracking the state of all connected SAVIOUR modules, including
their online/recording status and configuration sync state.

Config sync model:
  Each module has a `true_config` (last confirmed state reported by the module)
  and a `target_config` (what the controller intends the module to be configured
  as). A `ConfigSyncStatus` tracks whether these are in agreement:

    UNKNOWN  - No config received from module yet
    SYNCED   - true_config matches target_config (or no target has been set)
    PENDING  - A set_config command has been sent; awaiting confirmation
    FAILED   - The module confirmed a config that does not match target_config

Author: Andrew SG
"""

import logging
import threading
import time
from dataclasses import asdict, dataclass, field
from enum import StrEnum
from typing import Any

from src.controller.models import Module, ModuleStatus
from src.controller.module_build_sync import ModuleBuildSync


def _type_from_id(module_id: str) -> str:
    """Derive the module type from its ID (e.g. 'camera_a349' → 'camera')."""
    return module_id.rsplit("_", 1)[0] if "_" in module_id else module_id


# ---------------------------------------------------------------------------
# Config sync types
# ---------------------------------------------------------------------------

class ConfigSyncStatus(StrEnum):
    UNKNOWN = "UNKNOWN"   # No config received yet
    SYNCED  = "SYNCED"    # true_config == target_config (or no target set)
    PENDING = "PENDING"   # set_config sent, awaiting module confirmation
    FAILED  = "FAILED"    # Module confirmed a config that differs from target


@dataclass
class ModuleConfigState:
    """Holds both sides of a module's config plus the current sync status."""
    true_config:   dict[str, Any] = field(default_factory=dict)
    target_config: dict[str, Any] = field(default_factory=dict)
    status:        ConfigSyncStatus = ConfigSyncStatus.UNKNOWN
    pending_since: float = 0.0
    diffs:         list[tuple] = field(default_factory=list)  # [(path, true_val, target_val)]
    # Why the module refused the last set_config (e.g. a dual_camera cap),
    # shown on the card while status is FAILED.
    error:         str = ""


@dataclass
class ModuleRecordingState:
    """Latest self-reported local recording-pipeline summary from a module
    (pending/to_export/exported counts+sizes, grouped by session -- see
    Export.summarize_recording_state()). Live/point-in-time only, never
    persisted to sessions.json -- it's repopulated by polling, not durable
    session state, and could grow unbounded for a long-running habitat
    deployment if it were."""
    summary:       dict[str, Any] = field(default_factory=dict)
    last_reported: float = 0.0


# ---------------------------------------------------------------------------
# Modules
# ---------------------------------------------------------------------------

class Modules:
    """
    Single source of truth for all connected module state, including config.

    Replaces the previous split between `Modules` and `ModuleConfigs`.
    """

    # How long a module stays in READY/NOT_READY before reverting to DEFAULT
    READY_TIMEOUT_SECS = 120

    # Heartbeats are sent every 30 s by default; declare offline after 3 missed heartbeats
    HEARTBEAT_TIMEOUT_SECS = 90

    # A PENDING config sync that receives no ack within this window is marked FAILED
    # so the frontend doesn't show a permanent "pending" spinner.
    CONFIG_ACK_TIMEOUT_SECS = 30

    # Consecutive heartbeats required from an offline module before marking it online.
    # Prevents a single delayed/stale heartbeat from triggering spurious recovery actions.
    _ONLINE_HEARTBEAT_THRESHOLD = 2

    def __init__(self):
        self.logger = logging.getLogger(__name__)

        # Core module registry
        self._modules: dict[str, Module] = {}
        # Which modules run the controller's build (module_build_sync.py).
        self.build_sync = ModuleBuildSync()

        # Config state registry – keyed by module_id
        self._config_states: dict[str, ModuleConfigState] = {}

        # Latest local recording-pipeline summary – keyed by module_id.
        # Live-only, never persisted (see ModuleRecordingState docstring).
        self._recording_states: dict[str, ModuleRecordingState] = {}

        # Serialises config state reads/writes across received_module_config
        # and set_target_module_config, which may run on different threads.
        self._config_lock = threading.Lock()

        # IDs explicitly removed this session — suppress re-discovery until restart
        self._removed_ids: set = set()

        # Tracks consecutive heartbeats received from currently-offline modules.
        # Reset to 0 when the module goes offline; incremented on each heartbeat
        # while still offline; module marked online once threshold is reached.
        self._pending_online_counts: dict[str, int] = {}

        # Background thread: revert READY/NOT_READY modules that have timed out
        self._ready_timeout_thread = threading.Thread(
            target=self._ready_timeout_checker,
            daemon=True,
            name="ready-timeout-checker",
        )

        # Set by controller after construction
        self.facade = None


    # -----------------------------------------------------------------------
    # Lifecycle
    # -----------------------------------------------------------------------

    def start(self) -> None:
        self.logger.info("Starting Modules manager")
        self._ready_timeout_thread.start()


    # -----------------------------------------------------------------------
    # Module registry – add / remove / update identity
    # -----------------------------------------------------------------------

    def add_module(self, module: Module) -> None:
        self._modules[module.id] = module
        if module.id not in self._config_states:
            self._config_states[module.id] = ModuleConfigState()
        if module.id not in self._recording_states:
            self._recording_states[module.id] = ModuleRecordingState()
        self.logger.info(f"Module registered: {module.id} (name={module.name})")


    def remove_module(self, module_id: str) -> None:
        self._modules.pop(module_id, None)
        self._config_states.pop(module_id, None)
        self._recording_states.pop(module_id, None)
        self._removed_ids.add(module_id)
        self.broadcast_updated_modules()

    def is_removed(self, module_id: str) -> bool:
        return module_id in self._removed_ids

    def clear_removed(self, module_id: str) -> None:
        self._removed_ids.discard(module_id)


    def module_discovery(self, module: Module) -> None:
        """Called by Network when zeroconf reports a new or updated module."""
        if module.id in self._modules:
            # Known module re-announcing (avahi refresh, or the first mDNS
            # sighting of one auto-registered with ip=""). Replacing it with
            # this mostly-default Module would undo module_rediscovered()'s
            # preserved RECORDING status, so refresh only what the announcement
            # is the source of: the network identity, and the version (a
            # module auto-registered from its config reply before mDNS
            # arrived -- the usual order right after a fleet deploy -- has
            # version "" until this).
            existing = self._modules[module.id]
            version = module.version or existing.version
            identity = (existing.ip, existing.port, existing.zeroconf_name, existing.version)
            new_identity = (module.ip, module.port, module.zeroconf_name, version)
            if identity != new_identity:
                existing.ip = module.ip
                existing.port = module.port
                existing.zeroconf_name = module.zeroconf_name
                existing.version = version
                self.logger.info(
                    f"{module.id} re-announced via mDNS — refreshed network identity "
                    f"({identity} -> {new_identity})"
                )
                self.broadcast_updated_modules()
            else:
                self.logger.info(f"{module.id} re-announced via mDNS — no state change")
            return
        self.logger.info(f"Adding new module {module.id}")
        self.add_module(module)
        self.broadcast_updated_modules()
        # Kick off a retry loop — the immediate get_config in facade.module_discovery
        # may be dropped by ZMQ's slow-joiner window; this loop catches that.
        self._schedule_config_fetch(module.id)


    def module_rediscovered(self, module_id: str) -> None:
        """Called when zeroconf re-discovers a module previously marked offline."""
        if module_id not in self._modules:
            self.logger.warning(f"Rediscovery notice for unknown module {module_id} – ignoring")
            return
        self.logger.info(f"Module {module_id} rediscovered – marking online")
        self._modules[module_id].online = True
        # Don't overwrite RECORDING — a spurious mDNS re-announcement must not clear
        # the confirmed recording state and cause the frontend to show "Starting".
        if self._modules[module_id].status != ModuleStatus.RECORDING:
            self._modules[module_id].status = ModuleStatus.DEFAULT
        self.broadcast_updated_modules()


    def module_id_changed(self, old_id: str, new_id: str) -> None:
        if old_id in self._modules:
            self._modules[new_id] = self._modules.pop(old_id)
        if old_id in self._config_states:
            self._config_states[new_id] = self._config_states.pop(old_id)
        if old_id in self._recording_states:
            self._recording_states[new_id] = self._recording_states.pop(old_id)
        self.broadcast_updated_modules()


    def observe_build(self, module_id: str, health: dict) -> None:
        """A heartbeat's build fields (plans/module-version-sync.md);
        re-broadcast when the module's build state changes."""
        if module_id not in self._modules:
            return
        now = time.time()
        before = self.build_sync.info(module_id, now)
        self.build_sync.observe(
            module_id, build=health.get("build"),
            pinned=bool(health.get("build_pinned")),
            missing=health.get("missing_packages") or [],
            recording=bool(health.get("recording")), now=now)
        if self.build_sync.info(module_id, now) != before:
            self.broadcast_updated_modules()

    def build_sync_due(self) -> list[str]:
        """Modules to update now. Offline or vanished modules are taken out
        first; a change of state (e.g. an update timing out) re-broadcasts."""
        now = time.time()
        for mid in list(self.build_sync._mods):
            module = self._modules.get(mid)
            if module is None:
                self.build_sync.forget(mid)
            elif not module.online:
                self.build_sync.offline(mid)
        return self.build_sync.due(now)

    def update_module_version(self, module_id: str, version: str) -> None:
        if module_id not in self._modules:
            return
        if self._modules[module_id].version == version:
            return
        self._modules[module_id].version = version
        self.broadcast_updated_modules()

    def module_ip_changed(self, module_id: str, new_ip: str) -> None:
        if module_id not in self._modules:
            self.logger.warning(f"module_ip_changed called for unknown module {module_id}")
            return
        self._modules[module_id].ip = new_ip
        self.broadcast_updated_modules()


    def get_module_ip(self, module_id: str) -> str:
        module = self._modules.get(module_id)
        if module is None:
            raise KeyError(f"Module {module_id} not found")
        return module.ip


    # -----------------------------------------------------------------------
    # Status / health notifications
    # -----------------------------------------------------------------------

    def check_status(self, module_id: str, status_data: dict) -> None:
        """Reconcile recording state from a heartbeat payload."""
        module = self._modules.get(module_id)
        if module is None:
            return

        module.last_heartbeat_time = time.time()

        # Require _ONLINE_HEARTBEAT_THRESHOLD consecutive heartbeats before marking
        # an offline module back online, preventing a single stale heartbeat from
        # triggering spurious session-recovery actions.
        if not module.online:
            count = self._pending_online_counts.get(module_id, 0) + 1
            self._pending_online_counts[module_id] = count
            if count >= self._ONLINE_HEARTBEAT_THRESHOLD:
                self.logger.info(
                    f"Heartbeat {count}/{self._ONLINE_HEARTBEAT_THRESHOLD} from offline "
                    f"{module_id} — marking online"
                )
                self._pending_online_counts.pop(module_id, None)
                module.online = True
                self.broadcast_updated_modules()
            else:
                self.logger.info(
                    f"Heartbeat {count}/{self._ONLINE_HEARTBEAT_THRESHOLD} from offline "
                    f"{module_id} — waiting for more before marking online"
                )
            return

        is_recording = status_data.get("recording")
        status_changed = False
        if is_recording is True and module.status != ModuleStatus.RECORDING:
            module.status = ModuleStatus.RECORDING
            status_changed = True
        elif is_recording is False and module.status == ModuleStatus.RECORDING:
            module.status = ModuleStatus.DEFAULT
            status_changed = True

        if status_changed:
            self.broadcast_updated_modules()


    def notify_module_online_update(self, module_id: str, online: bool) -> None:
        module = self._modules.get(module_id)
        if module is None:
            return
        changed = module.online != online
        module.online = online
        if not online:
            module.status = ModuleStatus.OFFLINE
        elif changed:
            module.status = ModuleStatus.DEFAULT
        self.broadcast_updated_modules()


    def notify_module_readiness_update(self, module_id: str, ready: bool, message: str) -> None:
        module = self._modules.get(module_id)
        if module is None:
            return
        module.ready_message = message
        # A recording module stays RECORDING either way: its own readiness
        # check fails while it records ("Module is currently recording").
        if module.status == ModuleStatus.RECORDING:
            pass
        elif ready:
            module.status = ModuleStatus.READY
            module.ready_time = time.time()
        else:
            module.status = ModuleStatus.NOT_READY
        self.broadcast_updated_modules()


    def notify_recording_started(self, module_id: str, data: dict) -> None:
        if not data.get("recording"):
            self.logger.warning(
                f"recording_started received from {module_id} but recording=False – ignoring"
            )
            return
        if module_id in self._modules:
            self._modules[module_id].status = ModuleStatus.RECORDING
        self.broadcast_updated_modules()


    def notify_recording_stopped(self, module_id: str, data: dict) -> None:
        if module_id in self._modules:
            self._modules[module_id].status = ModuleStatus.DEFAULT
        self.broadcast_updated_modules()


    # -----------------------------------------------------------------------
    # Local recording-pipeline state (pending/to_export/exported summary)
    # -----------------------------------------------------------------------

    def update_recording_state(self, module_id: str, status_data: dict) -> None:
        """Store a module's latest report_recording_state response.

        status_data is the raw cmd_ack payload -- {"type", "command", plus
        the summarize_recording_state() dict spread in ("pending",
        "to_export", "exported")} -- so only keep the folder-summary keys.
        """
        summary = {
            k: v for k, v in status_data.items() if k in ("pending", "to_export", "exported")
        }
        state = self._recording_states.setdefault(module_id, ModuleRecordingState())
        state.summary = summary
        state.last_reported = time.time()

    def get_recording_state(self, module_id: str) -> ModuleRecordingState | None:
        return self._recording_states.get(module_id)

    def get_recording_states_for_session(self, module_ids: list) -> dict:
        """Return {module_id: {summary, last_reported}} for the given
        modules -- e.g. a session's member list -- omitting any module that
        has never reported (rather than a default-empty entry, so the
        frontend can distinguish "no report yet" from "reported and empty")."""
        result = {}
        for module_id in module_ids:
            state = self._recording_states.get(module_id)
            if state is not None and state.last_reported:
                result[module_id] = {
                    "summary": state.summary,
                    "last_reported": state.last_reported,
                }
        return result


    # -----------------------------------------------------------------------
    # Config management – the heart of the new design
    # -----------------------------------------------------------------------

    def received_module_config(self, module_id: str, config: dict) -> None:
        """
        Called when the module responds to a `get_config` or echoes config back
        after a successful `set_config`.

        Updates `true_config`, compares against `target_config`, and resolves
        the sync status accordingly.
        """
        # Auto-register must happen before taking the config lock so add_module
        # (which doesn't touch _config_states) doesn't deadlock if it ever calls back.
        if module_id not in self._modules:
            self.logger.warning(
                f"Received config for unregistered module {module_id} — "
                f"auto-registering (no prior zeroconf discovery, IP/version unknown)"
            )
            self.add_module(Module(
                id=module_id,
                name=module_id,
                type=_type_from_id(module_id),
                version="",
                ip="",
            ))

        with self._config_lock:
            state = self._get_or_create_config_state(module_id)
            state.true_config = config

            # Keep Module.config in sync for serialisation / frontend delivery
            if module_id in self._modules:
                self._modules[module_id].config = config
                self._update_module_name(module_id)

            # Resolve pending status if we were waiting for confirmation
            if state.target_config:
                self._resolve_sync_status(module_id, state)
            else:
                # No target set yet — treat initial fetch as synced baseline.
                # Store the filtered version so future diffs (which also filter
                # true_config) are comparing apples-to-apples.
                state.target_config = self._filter_private_keys(config)
                state.status = ConfigSyncStatus.SYNCED

        # Outside the lock — reconcile_framesync() calls back into
        # set_target_module_config(), which re-acquires it.
        module = self._modules.get(module_id)
        if module and "camera" in module.type and self.facade:
            self.facade.reconcile_framesync()

        self.broadcast_updated_modules()


    def adopt_module_config(self, module_id: str, config: dict) -> None:
        """Accept a config the module changed itself (e.g. a crop setting
        camera.width/height) as both its true and its target config, so it
        reads SYNCED instead of a mismatch against the stale target."""
        with self._config_lock:
            state = self._get_or_create_config_state(module_id)
            state.true_config = config
            state.target_config = self._filter_private_keys(config)
            state.diffs = []
            state.status = ConfigSyncStatus.SYNCED
            if module_id in self._modules:
                self._modules[module_id].config = config
        self.broadcast_updated_modules()

    # Sections a module writes itself to report what it found (hardware,
    # opened strips, learned values): applying a change can change them, so
    # they're never part of the target. Adding a TTL LED strip showed as
    # FAILED on led_strip_status.strips.* (ttl_2904, 2026-12-07).
    _MODULE_REPORTED_SECTIONS = frozenset(
        {"led_strip_status", "sound_hardware", "motor_learned_output",
         "sync_pulse_status"})

    def _resolve_sync_status(self, module_id: str, state) -> None:
        """Compare true vs target config and set SYNCED / FAILED. Caller
        holds _config_lock."""
        public_true = self._filter_private_keys(state.true_config or {})
        target = state.target_config or {}
        for sec in self._MODULE_REPORTED_SECTIONS:
            if sec in public_true:
                target[sec] = public_true[sec]
            else:
                target.pop(sec, None)
        state.target_config = target
        diffs = self._diff_dicts(public_true, target)
        state.diffs = diffs
        if diffs:
            self.logger.warning(f"Config mismatch for {module_id} after update: {diffs}")
            state.status = ConfigSyncStatus.FAILED
        else:
            state.status = ConfigSyncStatus.SYNCED

    def export_credentials_applied(self, module_id: str, creds: dict) -> None:
        """A module acked set_export_config: fold the credentials it now holds
        into the cached true_config and re-judge sync status.

        That ack carries no `config`, so without this the cached export
        section kept whatever get_config returned earlier -- on a fresh
        install, no password -- and the module showed FAILED (diff on
        export.share_password) although it held the right credentials and
        exported fine (desk camera_0f5d, 2026-10-02)."""
        if not creds:
            return
        with self._config_lock:
            state = self._config_states.get(module_id)
            if state is None or not state.true_config:
                return
            export = dict(state.true_config.get("export") or {})
            # Only keys the module's config (or the target) actually carries:
            # adding new ones would itself read as a diff against the target.
            known = set(export) | set((state.target_config or {}).get("export") or {})
            export.update({k: v for k, v in creds.items()
                           if k in known and v not in (None, "")})
            state.true_config = {**state.true_config, "export": export}
            # The controller sent these credentials, so they are the target
            # too. Without this, a target captured from an earlier get_config
            # (e.g. before the export share changed: basic->habitat switch,
            # 2026-11-05) kept the old share and the module read FAILED for
            # good although it held exactly what the controller pushed.
            if state.target_config:
                target_export = dict(state.target_config.get("export") or {})
                target_export.update({k: v for k, v in creds.items()
                                      if k in target_export and v not in (None, "")})
                state.target_config = {**state.target_config, "export": target_export}
            if module_id in self._modules:
                self._modules[module_id].config = state.true_config
            if state.target_config and state.status != ConfigSyncStatus.PENDING:
                self._resolve_sync_status(module_id, state)
        self.broadcast_updated_modules()

    def set_target_module_config(self, module_id: str, config: dict) -> None:
        """
        Called when the frontend submits a new config for a module (before the
        command is sent to the module). Records intent and marks status PENDING.
        """
        with self._config_lock:
            state = self._get_or_create_config_state(module_id)

            # Warn if submitted config is missing keys relative to current true config
            if state.true_config:
                missing = set(state.true_config.keys()) - set(config.keys())
                if missing:
                    self.logger.warning(
                        f"set_target_module_config for {module_id}: "
                        f"submitted config missing top-level keys: {missing}"
                    )

            state.target_config = config
            state.status = ConfigSyncStatus.PENDING
            state.pending_since = time.time()
            state.error = ""

        self.broadcast_updated_modules()


    def handle_set_config_failed(self, module_id: str, reason: str = "") -> None:
        """Called when the module explicitly rejects a set_config command."""
        state = self._config_states.get(module_id)
        if state:
            state.status = ConfigSyncStatus.FAILED
            state.error = str(reason or "")
            self.logger.error(
                f"set_config failed for {module_id}: {reason or 'unknown reason'}"
            )
        self.broadcast_updated_modules()


    def invalidate_config(self, module_id: str) -> None:
        """Clear a module's cached config so the next has_config() call returns False.
        Use this when we know the module has restarted and its config may be stale.
        """
        module = self._modules.get(module_id)
        if module and module.config:
            self.logger.info(f"Invalidating cached config for {module_id} (module came back online)")
            module.config = {}

    def get_config_sync_status(self, module_id: str) -> ConfigSyncStatus:
        state = self._config_states.get(module_id)
        return state.status if state else ConfigSyncStatus.UNKNOWN


    # -----------------------------------------------------------------------
    # Getters
    # -----------------------------------------------------------------------

    def get_modules(self) -> dict[str, Any]:
        """Return all modules serialised to dicts, ready for the frontend."""
        return self._serialise_modules()

    def has_config(self, module_id: str) -> bool:
        """Return True if the live module object has a populated config.

        Checks module.config rather than state.true_config so that a reconnecting
        module (whose Module object is replaced with a fresh empty-config instance
        by add_module) correctly returns False, allowing the heartbeat handler to
        re-request the config.
        """
        module = self._modules.get(module_id)
        return bool(module and module.config)


    def get_module_configs(self) -> dict[str, Any]:
        """Return config state for all modules, keyed by module_id."""
        result = {}
        for module_id, state in self._config_states.items():
            result[module_id] = {
                'true_config': state.true_config,
                'target_config': state.target_config,
                'status': state.status.value,
                'diffs': state.diffs,
            }
        return result


    def apply_section_to_type(self, module_type: str | None, section: str, section_data: dict):
        """
        Merge section_data into one config section for every module whose type
        contains module_type.  Pass module_type=None to target all modules.
        Stages each updated config via set_target_module_config and returns a
        list of (module_id, merged_filtered_config) so the caller can send the
        set_config commands.
        """
        targets = []
        for module_id, module in self._modules.items():
            if module_type is not None and module_type not in module.type:
                continue
            state = self._config_states.get(module_id)
            if not state:
                continue
            # Prefer target_config over true_config so rapid back-to-back calls
            # (e.g. loom_stimulus push followed by group push) accumulate rather
            # than each independently overwriting the other's change.
            base_config = state.target_config or state.true_config or {}
            merged = {**base_config, section: {**base_config.get(section, {}), **section_data}}
            filtered = self._filter_private_keys(merged)
            self.set_target_module_config(module_id, filtered)
            targets.append((module_id, filtered))
        self.logger.info(
            f"apply_section_to_type: staged section '{section}' for "
            f"{len(targets)} module(s) of type '{module_type}'"
        )
        return targets


    def apply_section_to_module(self, module_id: str, section: str, section_data: dict):
        """Merge section_data into one config section for a single module.

        Returns (module_id, merged_filtered_config) on success, or None if the
        module is unknown or has no confirmed config yet.
        """
        state = self._config_states.get(module_id)
        if not state or not (state.target_config or state.true_config):
            self.logger.warning(
                f"apply_section_to_module: no confirmed config for {module_id}"
            )
            return None
        base_config = state.target_config or state.true_config
        merged = {**base_config, section: {**base_config.get(section, {}), **section_data}}
        filtered = self._filter_private_keys(merged)
        self.set_target_module_config(module_id, filtered)
        return (module_id, filtered)


    def get_modules_by_target(self, target: str) -> dict[str, Any]:
        """
        Resolve a target string to a dict of modules.
        Target may be "all", a group name, or a specific module_id.
        """
        if not target:
            self.logger.error("get_modules_by_target called with empty target")
            return {}

        if target.lower() == "all":
            return self.get_modules()

        result = {}
        for module_id, module in self._modules.items():
            if module_id == target:
                return {module_id: asdict(module)}
            if module.group == target:
                result[module_id] = asdict(module)
        return result


    def is_module_recording(self, module_id: str) -> bool:
        # An offline module can't be recording as far as the controller can
        # tell, whatever stale RECORDING status it last had; otherwise the
        # liveness check can "recover" a session from an unplugged module.
        module = self._modules.get(module_id)
        return (module is not None and module.online
                and module.status == ModuleStatus.RECORDING)

    def is_module_online(self, module_id: str) -> bool:
        module = self._modules.get(module_id)
        return bool(module and module.online)


    # -----------------------------------------------------------------------
    # Broadcast
    # -----------------------------------------------------------------------

    def broadcast_updated_modules(self) -> None:
        """Push current module state (including config sync status) to the frontend."""
        if self.facade:
            self.facade.push_module_update_to_frontend(self._serialise_modules())


    # -----------------------------------------------------------------------
    # Private helpers
    # -----------------------------------------------------------------------

    def _schedule_config_fetch(self, module_id: str) -> None:
        """Spawn a daemon thread that retries get_config every 2 s until config arrives.

        This handles the ZMQ slow-joiner race: the immediate send right after
        zeroconf discovery may be dropped, so we keep asking until the module replies.
        """
        def _retry():
            for attempt in range(1, 11):
                time.sleep(2)
                if self.has_config(module_id):
                    self.logger.info(
                        f"Config confirmed for {module_id} (retry attempt {attempt})"
                    )
                    return
                self.logger.info(
                    f"Retrying get_config for {module_id} (attempt {attempt}/10)"
                )
                if self.facade:
                    self.facade.send_command(module_id, "get_config", {})
            self.logger.warning(
                f"Gave up fetching config for {module_id} after 10 retry attempts"
            )

        t = threading.Thread(
            target=_retry, daemon=True, name=f"cfg-fetch-{module_id}"
        )
        t.start()

    def _get_or_create_config_state(self, module_id: str) -> ModuleConfigState:
        if module_id not in self._config_states:
            self._config_states[module_id] = ModuleConfigState()
        return self._config_states[module_id]


    def _update_module_name(self, module_id: str) -> None:
        """Sync Module.name and Module.group from the module's confirmed config."""
        config = self._modules[module_id].config
        name = config.get("module", {}).get("name", "").strip()
        self._modules[module_id].name = name if name else module_id
        self._modules[module_id].group = config.get("module", {}).get("group", "").strip()


    def _serialise_modules(self) -> dict[str, dict[str, Any]]:
        """
        Convert _modules to plain dicts, augmenting each with config sync state
        so the frontend has everything it needs in one payload.
        """
        result = {}
        for module_id, module in self._modules.items():
            m = asdict(module)
            # StrEnum serialises fine, but be explicit for clarity
            m["status"] = module.status.value
            m.update(self.build_sync.info(module_id, time.time()))

            # Attach config sync state
            state = self._config_states.get(module_id)
            if state:
                m["config_sync_status"] = state.status.value
                m["config_diffs"] = state.diffs
                m["config_sync_error"] = (
                    state.error if state.status == ConfigSyncStatus.FAILED else "")
            else:
                m["config_sync_status"] = ConfigSyncStatus.UNKNOWN.value
                m["config_diffs"] = []
                m["config_sync_error"] = ""

            result[module_id] = m
        return result


    def _ready_timeout_checker(self) -> None:
        """Background thread: revert READY/NOT_READY modules that have timed out,
        mark online modules offline when their heartbeat goes stale, and expire
        PENDING config syncs that have received no ack within the timeout window."""
        while True:
            now = time.time()
            for module_id, module in list(self._modules.items()):
                if module.status in (ModuleStatus.READY, ModuleStatus.NOT_READY):
                    if now - module.ready_time > self.READY_TIMEOUT_SECS:
                        self.logger.info(
                            f"{module_id} timed out from {module.status} – reverting to DEFAULT"
                        )
                        module.status = ModuleStatus.DEFAULT
                        self.broadcast_updated_modules()

                # Heartbeat-based offline detection: only applies once at least one
                # heartbeat has been received (last_heartbeat_time > 0).
                if (module.online
                        and module.last_heartbeat_time > 0
                        and now - module.last_heartbeat_time > self.HEARTBEAT_TIMEOUT_SECS):
                    self.logger.warning(
                        f"{module_id} has not sent a heartbeat for "
                        f"{now - module.last_heartbeat_time:.0f}s — marking offline"
                    )
                    module.online = False
                    module.status = ModuleStatus.OFFLINE
                    self._pending_online_counts.pop(module_id, None)
                    if self.facade:
                        self.facade.remove_dealer(module_id)
                        try:
                            self.facade.on_status_change(module_id, 'offline')
                        except Exception as e:
                            self.logger.error(f"Error in status change callback: {e}")
                    self.broadcast_updated_modules()

            # Expire PENDING config syncs that have gone unacknowledged too long.
            timed_out = []
            with self._config_lock:
                for module_id, state in self._config_states.items():
                    if (state.status == ConfigSyncStatus.PENDING
                            and state.pending_since > 0
                            and now - state.pending_since > self.CONFIG_ACK_TIMEOUT_SECS):
                        self.logger.warning(
                            f"Config sync for {module_id} timed out after "
                            f"{now - state.pending_since:.0f}s with no ack — marking FAILED"
                        )
                        state.status = ConfigSyncStatus.FAILED
                        timed_out.append(module_id)
            if timed_out:
                self.broadcast_updated_modules()
                # A timed-out FrameSync transmitter no longer holds its
                # clients back (they pin to what it last confirmed).
                if self.facade and any(
                        "camera" in getattr(self._modules.get(m), "type", "")
                        for m in timed_out):
                    self.facade.reconcile_framesync()
            time.sleep(5)


    @staticmethod
    def _diff_dicts(a: dict, b: dict, path: str = "") -> list[tuple]:
        """
        Recursively diff two dicts. Returns a list of (path, value_in_a, value_in_b)
        tuples for every key that differs.
        """
        diffs = []
        for key in set(a) | set(b):
            new_path = f"{path}.{key}" if path else key
            val_a, val_b = a.get(key), b.get(key)
            if isinstance(val_a, dict) or isinstance(val_b, dict):
                # A dict missing on one side (e.g. camera.crop_rect, absent
                # from the save payload) is compared as {}: only a value
                # difference inside counts.
                diffs.extend(Modules._diff_dicts(val_a or {}, val_b or {}, new_path))
            elif val_a != val_b:
                # Compare resolved values, not key presence: None vs missing
                # is not a mismatch (it showed config sync as FAILED).
                diffs.append((new_path, val_a, val_b))
        return diffs

    @staticmethod
    def _filter_private_keys(obj: dict) -> dict:
        if not isinstance(obj, dict):
            return obj
        filtered = {}
        for k, v in obj.items():
            if k.startswith('_'):
                continue
            filtered_v = Modules._filter_private_keys(v) if isinstance(v, dict) else v
            # Drop keys whose entire value was private children
            if isinstance(filtered_v, dict) and len(filtered_v) == 0:
                continue
            filtered[k] = filtered_v
        return filtered
