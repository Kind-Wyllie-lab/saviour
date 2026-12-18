#!/usr/bin/env python3
"""
Module Config Manager

Centralizes configuration management for SAVIOUR modules, including:
- Loading configuration from environment variables, config files, and defaults
- Builds active_config.json from base_config.json and {module}_config.json
- Providing a consistent interface for accessing and modifying configuration values
- Validating configuration values
- Saving configuration changes
"""

import copy
import json
import logging
import os
import shutil
import threading
from typing import Any

_OLD_ACTIVE_CONFIG_PATH = "/usr/local/src/saviour/src/modules/config/active_config.json"

class Config:
    """Manages configuration for habitat modules"""

    # Config sections that hold persistent, operator-set *runtime state* rather
    # than settings: values keyed by something the static schema can't know
    # ahead of time (a hardware serial, a hand-drawn rectangle), that must
    # survive both the stale-key prune (load_module_config / set_all) and
    # reset_to_defaults(). For any of these that a module actually declares in
    # its <module>_config.json, the live values live in a sidecar file
    # (runtime_state.json) next to active_config.json and are overlaid
    # transparently by get()/get_all()/set()/set_all(), so nothing outside
    # Config has to know. Currently AudioMoth serial->port labels, the APA
    # motor's learned feedforward per setpoint, and each AudioMoth's measured
    # sync offset (sync_selftest) and per-AudioMoth setting overrides
    # (audiomoth_settings, e.g. gain), and the sound module's detected card,
    # outputs and file lengths (sound_hardware, for protocol checks), and
    # the TTL module's open LED strips (led_strip_status, likewise);
    # export.* credentials and
    # camera.crop_rect are candidates to move here.
    _SIDECAR_SECTIONS = ("audiomoth_labels", "motor_learned_output",
                         "audiomoth_sync_offsets_ms", "audiomoth_settings",
                         "sound_hardware", "led_strip_status",
                         "sync_pulse_status")
    _SIDECAR_FILENAME = "runtime_state.json"

    # Configuration that should be loaded from environment variables
    ENV_CONFIG_MAPPING = {
        "MODULE_CMD_PORT": "_communication.command_socket_port",
        "MODULE_STATUS_PORT": "_communication.status_socket_port",
        "CONTROLLER_USERNAME": "_controller_username",
        "CONTROLLER_PASSWORD": "_controller_password",
        "NAS_USERNAME": "_nas_username",
        "NAS_PASSWORD": "_nas_password"
    }

    def __init__(
        self,
        base_config_path: str | None = "/usr/local/src/saviour/src/modules/base_config.json",
        active_config_path: str | None = "/etc/saviour/module/active_config.json"
    ):
        """
        Initialize the configuration manager

        Args:
            config_file_path: Path to the base configuration file (optional)
            active_config_path: Path to the active configuration file (optional)
        """
        self.logger = logging.getLogger(__name__)
        self._lock = threading.Lock()

        self.base_config_path = os.path.abspath(base_config_path)
        self.active_config_path = os.path.abspath(active_config_path)
        self.config: dict[str, Any] = {}

        # Runtime-state sidecar (see _SIDECAR_SECTIONS). Empty until
        # load_module_config() learns which sections this module declares.
        self._sidecar_sections: set[str] = set()
        self._sidecar_path: str | None = None
        self._sidecar: dict[str, dict[str, Any]] = {}

        # One-time migration: copy active config from old in-tree location if needed
        if (not os.path.exists(self.active_config_path)
                and os.path.exists(_OLD_ACTIVE_CONFIG_PATH)):
            try:
                os.makedirs(os.path.dirname(self.active_config_path), exist_ok=True)
                shutil.copy2(_OLD_ACTIVE_CONFIG_PATH, self.active_config_path)
                self.logger.info(
                    f"Migrated active config: {_OLD_ACTIVE_CONFIG_PATH} → {self.active_config_path}"
                )
            except Exception as e:
                self.logger.warning(f"Could not migrate active config: {e}")

        # Load or build config
        if os.path.exists(self.active_config_path):
            self.logger.info(f"Loading existing active config: {self.active_config_path}")
            self.config = self._load_json(self.active_config_path)
            base = self._load_json(self.base_config_path)
            self._merge_defaults(self.config, base)
            self.save_active()
        else:
            self.logger.info(f"No active config found - building from base config: {self.base_config_path}")
            self.config = self._load_json(self.base_config_path)

        self._apply_env_override()
        self.logger.info(f"Module config loaded - {len(self.config)} parameters")


    def _apply_env_override(self):
        """Override config values using environment variables"""
        for env_var, config_key in self.ENV_CONFIG_MAPPING.items():
            if env_var in os.environ:
                value = os.environ[env_var]
                self._set_nested(config_key, value)


    def _set_nested(self, dotted_key, value):
        """Set a nested config value given a dotted key like 'a.b.c'."""
        keys = dotted_key.split(".")
        d = self.config
        for k in keys[:-1]:
            d = d.setdefault(k, {})
        d[keys[-1]] = value


    def load_module_config(self, module_config_path: str) -> None:
        """
        Load and merge module-specific config, then persist active_config.json
        Behaviour:
        - If active config does not exist: full merge
        - If active config does exist: only fill in missing keys
        """

        module_path = os.path.abspath(module_config_path)
        if not os.path.exists(module_path):
            self.logger.warning(f"Module config not found: {module_path}")
            return

        self.module_config_path = module_path
        module_config = self._load_json(module_path)

        # Build the merged defaults snapshot used by set_all to restore keys
        # that the stale-key pruning deletes when the controller's target_config
        # predates a newly-added base/module config key.
        self._combined_defaults: dict[str, Any] = {}
        self._merge_dicts(self._combined_defaults, self._load_json(self.base_config_path))
        self._merge_dicts(self._combined_defaults, module_config)

        # Extract keys from config and flatten to dot notation for easy comparison
        self.module_config_keys = self._flatten_keys(module_config)

        self.logger.info(f"Loading module config keys: {self.module_config_keys}")

        # Wire up the runtime-state sidecar for whichever _SIDECAR_SECTIONS this
        # module type actually declares, load it, and pull any values that a
        # pre-sidecar deployment left sitting in active_config.json into it (so
        # the prune below never sees them and they stop getting wiped on every
        # restart -- the original bug this fixes).
        self._sidecar_sections = {
            s for s in self._SIDECAR_SECTIONS if s in module_config
        }
        self._sidecar_path = os.path.join(
            os.path.dirname(self.active_config_path), self._SIDECAR_FILENAME
        )
        self._load_sidecar()
        self._migrate_sections_to_sidecar()

        if os.path.exists(self.active_config_path):
            # Active config exists: fill missing user-settable keys only, but always
            # re-apply _-prefixed internal defaults (they are developer-controlled and
            # must not be frozen at whatever value was in a stale active_config).
            self.logger.info("Active config present — filling missing keys; re-applying internal defaults")
            self._merge_defaults(self.config, module_config)
            self._merge_internal_defaults(self.config, module_config)
            # Build the reference structure (base ∪ module) and remove any key
            # from the live config that no longer appears in either source.
            # This ensures keys removed from config files don't persist forever
            # in active_config.json across restarts.
            reference: dict[str, Any] = {}
            self._merge_dicts(reference, self._load_json(self.base_config_path))
            self._merge_dicts(reference, module_config)
            self._prune_stale_keys(self.config, reference)
        else:
            # First-time run: perform full merge and create active config
            self.logger.info("No active config — performing full merge with module defaults")
            self._merge_dicts(self.config, module_config)

        self.logger.info(f"{len(self.module_config_keys)} new config parameters loaded from {module_config_path}")

        # Persist active config after merging defaults
        self.save_active()


    def _flatten_keys(self, config: dict[str, Any], parent_key=""):
        """Return a set of all nested keys in dotted notation"""
        keys = set()
        for key, value in config.items():
            full_key = f"{parent_key}.{key}" if parent_key else key
            if isinstance(value, dict):
                keys |= self._flatten_keys(value, full_key)
            else:
                keys.add(full_key)
        return keys


    def _load_json(self, path: str) -> dict[str, Any]:
        try:
            with open(path) as f:
                return json.load(f)
        except Exception as e:
            self.logger.error(f"Failed to load {path}: {e}")
            return {}


    def _merge_internal_defaults(self, target: dict[str, Any], source: dict[str, Any],
                                 path: str = "") -> None:
        """Recursively overwrite any _-prefixed keys in target with values from source.

        _-prefixed keys are internal developer defaults (not user-settable). They must
        always reflect the module config, so they are re-applied on every load even when
        an active_config already exists.

        A user-keyed map (``_USER_KEYED_MAPS``) already in target is left alone:
        its entries are the user's, so a default entry the user deleted stays
        deleted. Recursing into ttl.pins copied the default pin 19 (experiment
        clock) back on every TTL restart (ttl_2904, 2026-12-08).
        """
        for key, val in source.items():
            full_key = f"{path}.{key}" if path else key
            if isinstance(val, dict):
                if key in target and isinstance(target[key], dict):
                    if full_key not in self._USER_KEYED_MAPS:
                        self._merge_internal_defaults(target[key], val, full_key)
                else:
                    target[key] = val
            elif key.startswith("_"):
                target[key] = val

    # Maps whose keys are user data (a GPIO number, a strip name), not schema:
    # the shipped defaults are only a starting set. Default-merge, internal-
    # default merge and the startup prune treat them as one value: filled in
    # when missing, never merged or pruned key by key. Before this, every TTL
    # restart deleted pins added beyond the defaults (19, 26) and re-added a
    # deleted default pin.
    _USER_KEYED_MAPS = frozenset({"ttl.pins", "ttl.led_strips"})

    def _merge_defaults(self, target: dict[str, Any], defaults: dict[str, Any],
                        path: str = "") -> None:
        """
        Recursively merge defaults into target only for missing keys
        Does not overwrite existing values in target
        """
        for key, val in defaults.items():
            full_key = f"{path}.{key}" if path else key
            if key not in target:
                # Missing key - copy the default
                target[key] = copy.deepcopy(val)
            # Both present and both dicts - recurse
            elif (isinstance(target[key], dict) and isinstance(val, dict)
                    and full_key not in self._USER_KEYED_MAPS):
                self._merge_defaults(target[key], val, full_key)
                # Otherwise target has a value, do not overwrite


    def _prune_stale_keys(self, target: dict[str, Any], reference: dict[str, Any],
                          path: str = "") -> None:
        """Remove from *target* any non-private key absent from *reference*.

        Called after merging so that keys removed from base_config.json or the
        module config file don't accumulate in active_config.json across
        restarts.  _-prefixed (internal) keys are never pruned — they are
        managed by _merge_internal_defaults.

        "export" is skipped entirely — same exemption as set_all()'s
        _recursive_update (see its _NEVER_PRUNE_SECTIONS), but this is a
        genuinely separate pruning path: this one runs once at startup, via
        load_module_config(), comparing the loaded active_config.json against
        the static base_config.json/<module>_config.json files. export.*
        credentials (share_password in particular) are runtime-only, pushed
        via set_export_config and never present in those static files at all
        — so without this exemption, every single module restart deleted
        share_password via this path, independently of and in addition to
        the set_all() pruning already fixed. Confirmed live: "Pruning stale
        config key: share_password" logged on every restart, causing Samba
        export mounts to fail with a wrong (empty) password afterward.
        """
        for key in list(target.keys()):
            if key.startswith("_") or key == "export" or key in self._sidecar_sections:
                continue
            full_key = f"{path}.{key}" if path else key
            if key not in reference:
                self.logger.info(f"Pruning stale config key: {full_key}")
                del target[key]
            elif (isinstance(target[key], dict) and isinstance(reference.get(key), dict)
                    and full_key not in self._USER_KEYED_MAPS):
                self._prune_stale_keys(target[key], reference[key], full_key)

    # ── Runtime-state sidecar ──────────────────────────────────────────────
    def _load_sidecar(self) -> None:
        data = (self._load_json(self._sidecar_path)
                if self._sidecar_path and os.path.exists(self._sidecar_path) else {})
        self._sidecar = {
            s: dict(data.get(s) or {}) for s in self._sidecar_sections
        }

    def _save_sidecar(self) -> None:
        if not self._sidecar_path:
            return
        os.makedirs(os.path.dirname(self._sidecar_path), exist_ok=True)
        payload = {s: self._sidecar.get(s, {}) for s in self._sidecar_sections}
        with open(self._sidecar_path, "w") as f:
            json.dump(payload, f, indent=4)
        self.logger.info(f"Saved runtime state to {self._sidecar_path}")

    def _migrate_sections_to_sidecar(self) -> None:
        """Move any sidecar-section values still living in self.config (from a
        deployment that predates the sidecar) into the sidecar file, then strip
        them from self.config so the prune / active_config.json never carry
        them again. Existing sidecar values win over stale config ones."""
        changed = False
        for s in self._sidecar_sections:
            stale = self.config.pop(s, None)
            if isinstance(stale, dict) and stale:
                merged = dict(stale)
                merged.update(self._sidecar.get(s, {}))  # sidecar wins
                if merged != self._sidecar.get(s, {}):
                    self._sidecar[s] = merged
                    changed = True
        if changed:
            self.logger.info("Migrated runtime-state sections out of active_config")
            self._save_sidecar()

    def _sidecar_route(self, key: str):
        """(section, subkey|None) if *key* targets a live sidecar section, else None."""
        head, _, tail = key.partition(".")
        if head in self._sidecar_sections:
            return head, (tail or None)
        return None

    def _merge_dicts(self, base: dict[str, Any], override: dict[str, Any]) -> None:
        """Recursive merge - override values in base with override."""
        for key, val in override.items():
            # Check if current value is a dict, and recursively merge if so
            if (
                key in base
                and isinstance(base[key], dict)
                and isinstance(val, dict)
            ):
                self._merge_dicts(base[key], val)
            # If current value is not dict, override base value with new val
            else:
                base[key] = val


    def reset_to_defaults(self, module_config_path: str | None = None) -> None:
        """
        Delete active config (if exists) and rebuild from base + optional module config.
        Use this to intentionally discard runtime changes and reinstall defaults.
        Falls back to self.module_config_path if no path is provided.
        """
        try:
            if os.path.exists(self.active_config_path):
                os.remove(self.active_config_path)
                self.logger.info(f"Removed active config: {self.active_config_path}")
        except Exception as e:
            self.logger.error(f"Failed removing active config: {e}")

        # Rebuild from base, then overlay module defaults. The runtime-state
        # sidecar is deliberately left untouched: resetting *settings* to
        # defaults must not wipe operator-set device state (e.g. AudioMoth
        # serial->port labels).
        self.config = self._load_json(self.base_config_path)
        path = module_config_path or getattr(self, 'module_config_path', None)
        if path:
            module_config = self._load_json(path)
            self._merge_dicts(self.config, module_config)
        for s in self._sidecar_sections:
            self.config.pop(s, None)
        self.save_active()


    def _check_if_module_config_updated(self, key_path: str) -> bool:
        """
        Runs within set() and checks if a parameter which has been set belongs to the submodule

        args:
            key_path: dot separated path to the parameter
        """
        if hasattr(self, "module_config_keys") and key_path in self.module_config_keys:
            self.logger.info(f"Module-specific param updated: {key_path}")
            return True
        else:
            return False


    def save_active(self) -> None:
        """
        Save the aggregated config to active_config.json
        """
        os.makedirs(os.path.dirname(self.active_config_path), exist_ok=True)
        with open(self.active_config_path, "w") as f:
            json.dump(self.config, f, indent=4)
        self.logger.info(f"Saved active config to {self.active_config_path}")


    """Get and Set methods"""
    def get(self, key: str, default: Any = None) -> Any:
        """
        Get a configuration value by its key path

        Args:
            key_path: Dot-separated path to the configuration value
            default: Default value to return if key doesn't exist

        Returns:
            Configuration value or default if not found
        """
        route = self._sidecar_route(key)
        if route is not None:
            section, subkey = route
            values = self._sidecar.get(section, {})
            if subkey is None:
                return dict(values)
            return values.get(subkey, default)

        parts = key.split('.') # Split the . separated param into parts
        config = self.config

        for part in parts:
            if isinstance(config, dict):
                if part in config:
                    config = config[part]
                elif f"_{part}" in config: # Check for leading underscore
                    config = config[f"_{part}"]
                else:
                    config = default
            else:
                return default

        if config == None:
            self.logger.warning(f"config.get() returning None for {key}")
        return config


    def set(self, key_path: str, value: Any, persist: bool = True) -> bool:
        """Set value unless key is private (starts with underscore)."""
        route = self._sidecar_route(key_path)
        if route is not None:
            section, subkey = route
            values = self._sidecar.setdefault(section, {})
            if subkey is None:
                self._sidecar[section] = dict(value) if isinstance(value, dict) else {}
            elif values.get(subkey) == value:
                return True
            else:
                values[subkey] = value
            if persist:
                self._save_sidecar()
            return True

        parts = key_path.split('.')
        current = self.config

        for part in parts[:-1]:
            if part not in current or not isinstance(current[part], dict):
                current[part] = {}
            current = current[part]

        last = parts[-1]
        if last.startswith('_'):
            self.logger.warning(f"Attempt to modify read-only config key: {key_path}")
            return False

        if current.get(last) == value:
            return True

        current[last] = value
        if persist:
            self.save_active()

        if self._check_if_module_config_updated(key_path):
            # configure_module is wired by Module.__init__.
            self.configure_module([key_path])

        return True


    def set_many(self, updates: dict[str, Any], persist: bool = True) -> list[str]:
        """Set several dotted keys with one save and one configure_module()
        call, so keys that must change together (a crop and the output size
        it implies) reconfigure the camera once, never half-updated. Same
        rules as set() for each key; unlike set_all() it never prunes
        anything. Returns the keys that changed."""
        changed = []
        with self._lock:
            for key_path, value in updates.items():
                if self._sidecar_route(key_path) is not None:
                    raise ValueError(f"set_many doesn't handle sidecar key {key_path}")
                parts = key_path.split('.')
                if parts[-1].startswith('_'):
                    self.logger.warning(f"Attempt to modify read-only config key: {key_path}")
                    continue
                current = self.config
                for part in parts[:-1]:
                    if part not in current or not isinstance(current[part], dict):
                        current[part] = {}
                    current = current[part]
                if current.get(parts[-1]) == value:
                    continue
                current[parts[-1]] = value
                changed.append(key_path)
        if changed and persist:
            self.save_active()
        module_keys = [k for k in changed if self._check_if_module_config_updated(k)]
        if module_keys:
            # configure_module is wired by Module.__init__.
            self.configure_module(module_keys)
        return changed


    def get_all(self) -> dict[str, Any]:
        """
        Get the entire configuration, with runtime-state sidecar sections
        overlaid so callers (get_config -> controller/frontend, get_diagnostics)
        see the live values even though they no longer live in self.config.
        """
        out = self.config.copy()
        for s in self._sidecar_sections:
            out[s] = dict(self._sidecar.get(s, {}))
        return out


    def set_all(self, updates: dict, persist: bool = False) -> None:
        """
        Update multiple config keys at once.

        Args:
            updates: dict with new values (can be nested)
            persist: whether to save active_config after update
        """

        self.logger.info("Set_all called for config")
        config_updated = False
        updated_keys = []

        # Keys/sections that must survive an update omitting them, because they're
        # never part of the normal save payload for the thing that touches them:
        # - export: system-managed (set via set_export_config), not the frontend's
        #   editable config; a module config save whose cached snapshot lacks
        #   it (e.g. right after a reconnect) would otherwise wipe the live
        #   share_password.
        # - camera.crop_rect: set only by set_camera_crop, never in the normal
        #   save payload, so any camera config save would reset it to None.
        _NEVER_PRUNE_SECTIONS = {"export"} | self._sidecar_sections
        _NEVER_PRUNE_KEYS = {"camera.crop_rect"}

        # Runtime-state sections (e.g. audiomoth_labels) don't live in
        # self.config at all — pull them out of the payload and apply them to
        # the sidecar. The frontend save sends the complete map for these, so
        # full-replace is correct (a cleared label drops the serial).
        updates = dict(updates)
        for s in list(self._sidecar_sections):
            if s in updates and isinstance(updates[s], dict):
                new_section = {k: v for k, v in updates.pop(s).items()
                               if v not in (None, "")}
                if new_section != self._sidecar.get(s, {}):
                    self._sidecar[s] = new_section
                    updated_keys.append(s)
                    config_updated = True
                    self._save_sidecar()
            else:
                updates.pop(s, None)

        def _recursive_update(target, source, parent_key=""):
            nonlocal config_updated
            for k, v in source.items():
                full_key = f"{parent_key}.{k}" if parent_key else k
                if isinstance(v, dict) and isinstance(target.get(k), dict):
                    _recursive_update(target[k], v, full_key)
                    # Remove non-private keys that exist in target but were deleted from source
                    # (e.g. a pin removed via the frontend). Skip _-prefixed keys — those are
                    # internal defaults that filterPrivateKeys strips before saving.
                    if full_key in _NEVER_PRUNE_SECTIONS:
                        continue
                    for stale in [sk for sk in list(target[k]) if sk not in v and not sk.startswith("_")]:
                        if f"{full_key}.{stale}" in _NEVER_PRUNE_KEYS:
                            continue
                        del target[k][stale]
                        config_updated = True
                        updated_keys.append(f"{full_key}.{stale}")
                # Use .get() so new keys (e.g. a freshly added pin) don't raise KeyError
                elif target.get(k) != v:
                    target[k] = v
                    config_updated = True
                    updated_keys.append(full_key)

        with self._lock:
            _recursive_update(self.config, updates)
            # Re-merge base and module defaults so keys absent from the controller's
            # push (e.g. newly-added base_config keys it hasn't seen yet) are
            # restored rather than left deleted by the stale-key pruning above.
            if hasattr(self, "_combined_defaults"):
                self._merge_defaults(self.config, self._combined_defaults)

        self.logger.info(f"Finished updating config. Updated keys: {updated_keys}")

        module_config_updated_keys = [] # Array to store updated module configs
        if self.module_config_keys:
            for key in updated_keys:
                if key in self.module_config_keys:
                    self.logger.info("Module specific config updated")
                    module_config_updated_keys.append(key)

        if persist:
            self.save_active()

        if config_updated == True:
            self.logger.info("Config updated was True")
            self.configure_module(updated_keys)

_SENSITIVE_KEY_FRAGMENTS = {"password", "credential", "secret", "token"}


def sanitise_config(cfg: dict) -> dict:
    """Copy of `cfg` with the value of every key that names a password,
    credential, secret or token (at any depth) replaced by "***"."""
    out = {}
    for k, v in cfg.items():
        if any(s in k.lower() for s in _SENSITIVE_KEY_FRAGMENTS):
            out[k] = "***"
        elif isinstance(v, dict):
            out[k] = sanitise_config(v)
        else:
            out[k] = v
    return out
