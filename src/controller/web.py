#!/usr/bin/env python3
"""
Controller Web Interface

Handles user interaction with the habitat controller, including:
- Web based GUI
- Command parsing and execution
- Help system and module listing

Author: Andrew SG
Created: ?
"""


import contextlib
import csv
import hashlib
import hmac
import io
import json
import logging
import os
import re
import secrets
import subprocess
import sys
import threading
import time
import zipfile
from abc import ABC
from collections import deque
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path

from engineio.payload import Payload
from flask import (
    Flask,
    Response,
    jsonify,
    request,
    send_file,
    send_from_directory,
)
from flask_socketio import SocketIO

from src.controller import compose, framesync_check, rest_api, shutdown_wait
from src.controller import system_update as su
from src.controller.config import Config
from src.controller.dashboard_views import DashboardViewStore, ViewError
from src.controller.fonts import MAX_UPLOAD_BYTES as FONT_MAX_UPLOAD_BYTES
from src.controller.fonts import MIME_BY_EXT as FONT_MIME_BY_EXT
from src.controller.fonts import FontError, FontStore
from src.controller.storage_forecast import fill_forecast

# A browser batches the requests it sends before its websocket is up into one
# long-polling POST; the web UI's pages ask for ~20 things at once on load,
# and engineio rejects a POST of more than 16 packets outright ("Too many
# packets in payload"), dropping every request in it (seen 2026-12-16: saved
# dashboard views missing on about half of page loads).
SOCKETIO_MAX_DECODE_PACKETS = 256
# Where releases are published (.github/workflows/release-site.yml).
DEFAULT_RELEASE_URL = "https://kind-wyllie-lab.github.io/saviour/releases/"
Payload.max_decode_packets = SOCKETIO_MAX_DECODE_PACKETS
from src.controller.themes import ThemeError, ThemeStore
from src.shared import timestamps
from src.shared.cifs import cifs_mount_cmd, unmount
from src.shared.data_rate import (
    bytes_per_s_to_mb_per_min,
    estimate_recording_bytes_per_s,
    runway_minutes,
)
from src.shared.supervised import supervise
from src.shared.zip_extract import extract_preserving_permissions

_SENSITIVE_KEY_FRAGMENTS = {"password", "credential", "secret", "token"}

import queue as _queue


class _QueueStream(io.RawIOBase):
    """Write-only, non-seekable stream that feeds chunks into a SimpleQueue.
    Used to stream a ZipFile to an HTTP response without buffering in RAM
    or writing to a temp file. zipfile detects seekable()=False and switches
    to data-descriptor mode (writes CRC/sizes after data, no back-seeking).
    """
    def __init__(self, q: "_queue.SimpleQueue"):
        self._q = q
    def write(self, b: bytes) -> int:
        self._q.put(bytes(b))
        return len(b)
    def writable(self) -> bool: return True
    def seekable(self) -> bool: return False
    def readable(self) -> bool: return False


class _CsvSink:
    """No-op file that csv.writer writes one formatted row to; write() hands
    the row straight back so a generator can yield it. Same trick as
    Health._CsvEcho — kept separate to avoid a cross-module import."""
    def write(self, row: str) -> str:
        return row

def _sanitise_config_dict(cfg: dict) -> dict:
    """Recursively redact values whose key contains a sensitive word."""
    out = {}
    for k, v in cfg.items():
        if any(s in k.lower() for s in _SENSITIVE_KEY_FRAGMENTS):
            out[k] = "***"
        elif isinstance(v, dict):
            out[k] = _sanitise_config_dict(v)
        else:
            out[k] = v
    return out


def _journalctl(args: list, timeout: int = 20) -> str:
    """Run a journalctl query, returning stdout or a short error string.
    Never raises — a bug report should collect whatever it can."""
    try:
        r = subprocess.run(
            ["journalctl", "--no-pager", *args],
            capture_output=True, text=True, timeout=timeout, check=False,
        )
        if r.returncode == 0:
            return r.stdout or "(no output)"
        return f"journalctl {' '.join(args)} -> rc={r.returncode}: {r.stderr.strip()}"
    except Exception as e:
        return f"journalctl {' '.join(args)} failed: {e}"


MODULE_VARIANTS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                   "..", "modules", "variants")


def list_module_types(variants_dir: str = MODULE_VARIANTS_DIR) -> list[dict]:
    """[{type, name, description}] for every module variant with a
    variant.conf (what saviour-config offers), template excluded."""
    out = []
    try:
        entries = sorted(os.listdir(variants_dir))
    except OSError:
        return out
    for slug in entries:
        conf = os.path.join(variants_dir, slug, "variant.conf")
        if slug == "template" or not os.path.isfile(conf):
            continue
        values = {}
        try:
            with open(conf) as f:
                for line in f:
                    key, sep, value = line.strip().partition("=")
                    if sep and key in ("NAME", "DESCRIPTION"):
                        values[key] = value.strip().strip('"')
        except OSError:
            continue
        out.append({"type": slug, "name": values.get("NAME", slug),
                    "description": values.get("DESCRIPTION", "")})
    return out


def _filter_private_keys(d: dict) -> dict:
    """Return a deep copy of *d* with all keys starting with '_' removed.

    Prevents the frontend from overwriting internal config keys such as
    _communication.*, _codec, etc. that are managed server-side only.
    """
    result = {}
    for k, v in d.items():
        if k.startswith("_"):
            continue
        result[k] = _filter_private_keys(v) if isinstance(v, dict) else v
    return result


def _list_dir_backups(backup_dir: str) -> list[dict]:
    """Newest-first list of snapshot subdirs under *backup_dir*, each as
    {name, version, created_at, reason} read from its .backup_meta.json
    (any missing/unreadable -> None). Dir names are `<UTC-ts>_<version>`
    so a reverse lexical sort is chronological."""
    try:
        names = [d for d in os.listdir(backup_dir)
                 if os.path.isdir(os.path.join(backup_dir, d))]
    except FileNotFoundError:
        return []
    out = []
    for name in names:
        meta = {}
        try:
            with open(os.path.join(backup_dir, name, ".backup_meta.json")) as f:
                meta = json.load(f)
        except (OSError, ValueError):
            pass
        out.append({"name": name, "version": meta.get("version"),
                    "created_at": meta.get("created_at"),
                    "reason": meta.get("reason")})
    out.sort(key=lambda b: b["name"], reverse=True)
    return out


def _prune_dir_backups(backup_dir: str, keep: int) -> list[str]:
    """Delete all but the *keep* newest snapshots in *backup_dir*.
    Returns the names removed."""
    import shutil as _shutil
    removed = []
    for stale in _list_dir_backups(backup_dir)[keep:]:
        _shutil.rmtree(os.path.join(backup_dir, stale["name"]),
                       ignore_errors=True)
        removed.append(stale["name"])
    return removed


# Written by saviour-config's run_configuration() when a device becomes a
# controller or its controller type changes; removed by the web UI once the
# operator has completed first-run setup (name / location / variant confirm).
# Transient systemd unit for mend.sh on the controller (run_controller_mend);
# the same name modules use, so a second request finds it running.
CONTROLLER_MEND_UNIT = "saviour-mend"
_FIRST_RUN_SENTINEL = "/var/lib/saviour/first_run"
# The web UI admin password a new controller starts with (saviour-config
# writes it too when its first-time prompt is left blank). Documented, like a
# Pi image's default login; change it from the account menu or saviour-config.
DEFAULT_ADMIN_PASSWORD = "saviour"
_PROVISION_CONFIG = "/etc/saviour/config"


def _read_first_run_sentinel() -> dict | None:
    """Return the parsed first-run sentinel ({'reason', 'type', 'created'}),
    or None if it doesn't exist (the normal steady state)."""
    try:
        with open(_FIRST_RUN_SENTINEL) as f:
            out = {}
            for line in f:
                line = line.strip()
                if "=" in line and not line.startswith("#"):
                    k, _, v = line.partition("=")
                    out[k.strip()] = v.strip()
            return out
    except FileNotFoundError:
        return None
    except OSError:
        # Unreadable for some other reason -- treat as "no first run needed"
        # rather than wedging the UI on a permissions quirk.
        return None


def _provisioned_device_type() -> str | None:
    """The controller TYPE saviour-config last provisioned (from
    /etc/saviour/config), for the modal to compare against the frontend's
    own built VITE_VARIANT. None if the file isn't present (e.g. dev)."""
    try:
        with open(_PROVISION_CONFIG) as f:
            for line in f:
                line = line.strip()
                if line.startswith("TYPE="):
                    return line[len("TYPE="):].strip().strip('"').strip("'") or None
    except OSError:
        return None
    return None


class Web(ABC):  # noqa: B024 -- subclassed per rig; no required overrides
    # Outside the JSON config files on purpose -- those are readable/mergeable
    # via the config-sync socket events, and a credential has no business
    # sitting somewhere "get_controller_config" could ever echo back.
    _ADMIN_CREDENTIALS_FILE = "/etc/saviour/admin_credentials"
    # The deployment's SSH CA public key + revocation list, and this
    # controller's own SSH public key (for its SSH to its modules), set with
    # saviour-config on the controller; modules fetch them from /ssh/<file>.
    # Only these names: the controller's private key sits in the same dir.
    _SSH_TRUST_DIR = "/etc/saviour/ssh"
    _SSH_TRUST_FILES = {"user_ca.pub": "text/plain",
                        "revoked_keys.krl": "application/octet-stream",
                        "login_mode": "text/plain",
                        "controller_key.pub": "text/plain"}

    # Named API tokens for external programs (pyControl etc.) hitting
    # /api/v1 -- an alternative to handing out the web-UI admin password,
    # so a token baked into a script can be revoked on its own. Same
    # rationale as above for living outside the JSON config: only sha256
    # hashes are stored here, never the token itself.
    _API_TOKENS_FILE = "/etc/saviour/api_tokens.json"

    # How long NAS free-space history is kept for the Storage page trend.
    _NAS_HISTORY_RETENTION_S = 30 * 24 * 3600
    # Max points returned to the chart / a single CSV export.
    _NAS_HISTORY_MAX_POINTS = 1440

    # Fleet recording-rate history (MB/min written across all recording
    # modules), sampled once per _nas_monitor_loop pass. Same retention /
    # down-sampling as the NAS trend; complements it by showing the rate
    # directly (and before the share's free-space slope reflects it).
    _DATA_RATE_HISTORY_RETENTION_S = 30 * 24 * 3600
    _DATA_RATE_HISTORY_MAX_POINTS = 1440

    def __init__(self, config: Config):
        self.logger = logging.getLogger(__name__)
        self.config = config

        # Operator-defined colour themes, one JSON file each, alongside the
        # active config (built-ins are hardcoded in the frontend). Injected
        # into every controller_config_response as frontend.custom_themes.
        self.theme_store = ThemeStore(
            os.path.join(os.path.dirname(self.config.active_config_path), "themes"),
            logger=self.logger,
        )

        # Operator-added fonts (uploaded by a browser, served from /fonts/ so
        # browsers without internet get them). Injected into every
        # controller_config_response as frontend.custom_fonts.
        self.font_store = FontStore(
            os.path.join(os.path.dirname(self.config.active_config_path), "fonts"),
            logger=self.logger,
        )

        # Operator-defined dashboard layouts ("Saved Views"), one JSON file
        # each, alongside the active config. Served via get_dashboard_views /
        # save_dashboard_view rather than riding the controller-config payload.
        self.view_store = DashboardViewStore(
            os.path.join(os.path.dirname(self.config.active_config_path),
                         "dashboard_views"),
            logger=self.logger,
        )

        # Get the port from the config
        self.port = self.config.get("interface.web_interface_port")
        # Address the server listens on. The controller sets this to its eth0
        # address before start() (interface.listen_on = "lan"), so the UI /
        # REST API aren't served on wlan0; reach it over Tailscale with
        # `tailscale serve` (docs/NETWORK_FIREWALL.md).
        self.host = "0.0.0.0"

        # Flask setup. static_folder=None here deliberately disables Flask's
        # own auto-registered '/<path:filename>' static route -- it and our
        # own catch-all serve() route below (also path-based, so a deep
        # client-side route like /recording/sessions/<name> matches it) tie
        # on routing weight, and Werkzeug resolves ties by registration
        # order, so Flask's rule (registered first, during this
        # constructor) always won and shadowed serve()'s index.html
        # fallback entirely -- a nonexistent static path 404'd outright
        # instead of falling through to the SPA shell. static_folder is
        # still set as a plain attribute right after construction so
        # serve() below (self.app.static_folder) keeps working exactly as
        # it already assumed.
        self.app = Flask(__name__, static_folder=None)
        self.app.static_folder = "frontend/dist"
        self.socketio = SocketIO(self.app, host="0.0.0.0", cors_allowed_origins="*", async_mode='threading')

        # Default experiment metadata
        self.experiment_metadata = {
            'experimenter': '',
            'experiment': '',
            'rat_id': '',
            'strain': '',
            'batch': '',
            'stage': '',
            'trial': ''
        }
        self.current_experiment_name = self._generate_experiment_name() # To be constructed from metadata, or overriden

        # Register routes and webhooks
        self._register_routes()
        self._register_socketio_events()
        self._register_compose_events()
        self._register_framesync_events()
        self._register_dashboard_view_events()

        # Store module readiness state in memory
        self.module_readiness = {}  # {module_id: {'ready': bool, 'timestamp': float, 'checks': dict, 'error': str}}

        self.rest_facade = True
        if self.rest_facade:
            self._register_rest_facade_routes()

        # Resource-oriented REST API (/api/v1) for external experiment
        # controllers (pyControl etc.) -- see src/controller/rest_api.py.
        # A thin bearer-authed layer over the same ControllerFacade the
        # Socket.IO handlers use. The older /facade/* routes stay as-is.
        self.app.register_blueprint(rest_api.create_api_blueprint(self))

        # NAS health state + a rolling free-space history for the Storage page's
        # trend chart. One sample per _nas_monitor_loop pass (default 5 min);
        # pruned by age, so retention is stable if the interval is retuned.
        self._nas_health = {"status": "unknown", "error": None, "checked_at": None}
        self._nas_history: deque = deque()
        # (ts, fleet_mb_per_min, {module_id: mb_per_min}) — the per-module dict
        # only holds modules recording at that sample, so it stays small.
        self._data_rate_history: deque = deque()
        self._load_storage_history()
        self._nas_monitor_stop = threading.Event()

        # Running flag
        self._running = False

        # Lazily-built background worker for the "compose aggregated video"
        # page — spun up on first request so no thread starts before the
        # app is serving.
        self._compose_worker = None
        self._compose_preview_queue = None   # compose.PreviewQueue, lazy
        # Same, for automatic framesync/PTP sync-quality validation.
        self._framesync_worker = None

        # Set up paths
        self.habitat_share_dir = Path(self.config.get("export.mount_path", "/home/pi/controller_share"))

        # Upload state for chunked update package uploads
        self._upload_chunks: dict = {}
        self._upload_meta: dict = {}
        self._upload_lock = threading.Lock()
        # Chunked HEF upload for one module (apa_camera's tracking model);
        # shares _upload_lock with the update upload.
        self._hef_upload: dict = {}

        # Bug report state
        self._diag_pending: dict = {}   # module_id → {'event': Event, 'data': None}
        self._diag_lock = threading.Lock()
        self._bug_report_store: dict = {}  # token → bytes (at most one kept)

        # Authenticated Socket.IO connections (by request.sid). Guests can
        # connect and read state; anything mutating/destructive requires the
        # connection to be in this set. Membership is per-connection, not
        # per-browser -- a reconnect must re-authenticate (the client resends
        # stored credentials via the Socket.IO auth handshake, see
        # handle_connect below).
        self._authenticated_sids: set = set()
        self._auth_lock = threading.Lock()
        # Every connected browser tab (by request.sid, guest or admin) ->
        # {"ip", "via_proxy", "since"}, guarded by _auth_lock. Broadcast as
        # clients_update so each UI can show who else is connected and warn
        # before a risky action while another admin is (see _clients_payload).
        self._clients: dict = {}

        # Callables (module_id, status) that see every module status before
        # the dispatch below, including the types it handles itself
        # (rfid_read, cmd_ack, ...). For a rig variant that needs those as
        # well as the web UI does (habitat gate mapping). Observers only:
        # their return value and exceptions don't affect dispatch.
        self.module_status_listeners: list = []
        # new module id -> old id, for a module changing type (forget the
        # old one when the new one first reports).
        self._pending_retypes: dict[str, str] = {}

        # Short-lived tokens authorizing a plain browser GET (session file/
        # zip downloads) -- a Socket.IO connection being in
        # _authenticated_sids doesn't help those routes at all, since a
        # plain <a>/window.location download carries no Socket.IO session
        # and can't attach a custom Authorization header the way an
        # external script hitting /facade/send_command can. Minted only
        # over an already-authenticated socket (see request_download_token
        # below), token → expiry epoch.
        self._download_tokens: dict = {}
        self._download_token_lock = threading.Lock()

        # Subscribers to the /api/v1/events SSE stream. Each is a bounded
        # queue.Queue; _publish_api_event() fans an event dict out to all
        # of them (dropping it for any that are full rather than blocking).
        self._event_subscribers: list = []
        self._event_lock = threading.Lock()


    def _event_subscribe(self) -> "object":
        """Register a new SSE subscriber queue and return it."""
        q = _queue.Queue(maxsize=256)
        with self._event_lock:
            self._event_subscribers.append(q)
        return q

    def _event_unsubscribe(self, q) -> None:
        with self._event_lock:
            try:
                self._event_subscribers.remove(q)
            except ValueError:
                pass

    def _publish_api_event(self, event_type: str, payload: dict | None = None) -> None:
        """Fan a typed event out to every /api/v1/events subscriber.
        Best-effort and non-blocking: a subscriber whose queue is full
        misses this event. Safe to call from any thread, and a no-op when
        nobody is listening."""
        with self._event_lock:
            subs = list(self._event_subscribers)
        if not subs:
            return
        event = {"type": event_type, "ts": time.time(), **(payload or {})}
        for q in subs:
            try:
                q.put_nowait(event)
            except _queue.Full:
                pass


    def _generate_experiment_name(self) -> str:
        """Generate experiment name from metadata, skipping empty fields."""
        md = self.experiment_metadata
        parts = []

        # Iterate through metadata keys in desired order
        # strain and batch are omitted from the path (they are still saved in session_metadata.json)
        for key in ['experiment', 'rat_id', 'stage', 'trial']:
            value = str(md.get(key, "")).strip()
            if value:  # Only append non-empty strings
                parts.append(value)

        # Join non-empty parts with underscores
        name = "-".join(parts)

        if name == "":
            name = "NO-NAME"

        return name


    def _write_admin_password(self, password: str) -> None:
        """Write the admin password to disk, mode 600."""
        os.makedirs(os.path.dirname(self._ADMIN_CREDENTIALS_FILE), exist_ok=True)
        fd = os.open(self._ADMIN_CREDENTIALS_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(password)


    def _get_or_create_admin_password(self) -> str:
        """Return the shared admin password, writing the documented default
        (DEFAULT_ADMIN_PASSWORD) on first use, like a Pi image's default
        login. Single shared credential (no per-user accounts) --
        proportionate to a closed single-lab network (LAN access is the
        trust boundary); gates mutating/destructive actions so an operator
        can't break a run by accident, while read-only status stays open to
        any guest connection. Rigs set up before the default keep their
        random password. The Controller Config card notes when the default
        is still in use (_admin_password_is_default)."""
        try:
            with open(self._ADMIN_CREDENTIALS_FILE) as f:
                password = f.read().strip()
                if password:
                    return password
        except FileNotFoundError:
            pass
        password = DEFAULT_ADMIN_PASSWORD
        self._write_admin_password(password)
        self.logger.warning(
            f"Wrote the default admin password to {self._ADMIN_CREDENTIALS_FILE} "
            f"-- change it from the web UI (account menu) or saviour-config."
        )
        return password


    def _admin_password_is_default(self) -> bool:
        """True while the admin password is still DEFAULT_ADMIN_PASSWORD."""
        return hmac.compare_digest(self._get_or_create_admin_password(),
                                   DEFAULT_ADMIN_PASSWORD)


    def _check_admin_password(self, password) -> bool:
        """Constant-time check of a client-supplied password against the
        admin credential."""
        expected = self._get_or_create_admin_password()
        return hmac.compare_digest(str(password or ""), expected)


    # -- API token store (named bearer tokens for /api/v1) ------------- #

    def _load_api_tokens(self) -> list:
        """List of {"name", "hash", "created"} dicts from _API_TOKENS_FILE.
        Cached on the file's mtime. Missing/corrupt file -> []."""
        try:
            mtime = os.path.getmtime(self._API_TOKENS_FILE)
        except OSError:
            self._api_tokens_cache = (None, [])
            return []
        cache = getattr(self, "_api_tokens_cache", (None, []))
        if cache[0] == mtime:
            return cache[1]
        try:
            with open(self._API_TOKENS_FILE) as f:
                data = json.load(f)
            tokens = [t for t in data if isinstance(t, dict) and t.get("hash")]
        except (OSError, ValueError):
            tokens = []
        self._api_tokens_cache = (mtime, tokens)
        return tokens

    def _persist_api_tokens(self, tokens: list) -> None:
        """Atomically rewrite the token file (write temp + os.replace), so a
        crash mid-write can't truncate it and lose every token."""
        path = self._API_TOKENS_FILE
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = f"{path}.{os.getpid()}.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(tokens, f, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
        finally:
            try:
                os.unlink(tmp)
            except OSError:
                pass
        self._api_tokens_cache = (None, [])  # force reload

    @staticmethod
    def _hash_api_token(token: str) -> str:
        return hashlib.sha256((token or "").encode()).hexdigest()

    def _api_token_entry(self, token: str) -> "dict | None":
        """The stored token record matching this raw token, or None."""
        if not token:
            return None
        h = self._hash_api_token(token)
        for t in self._load_api_tokens():
            if hmac.compare_digest(t["hash"], h):
                return t
        return None

    def _api_token_matches(self, token: str) -> bool:
        return self._api_token_entry(token) is not None

    def mint_api_token(self, name: str, readonly: bool = False) -> dict:
        """Create a named API token. Returns {"name", "token", "created",
        "readonly"}; the raw token is shown here once and never
        recoverable after. A read-only token can call GET routes only."""
        name = (name or "").strip()
        if not name:
            return {"success": False, "error": "Token name cannot be empty"}
        tokens = list(self._load_api_tokens())
        if any(t["name"] == name for t in tokens):
            return {"success": False, "error": f"Token '{name}' already exists"}
        raw = secrets.token_urlsafe(32)
        created = datetime.now(UTC).isoformat()
        tokens.append({"name": name, "hash": self._hash_api_token(raw),
                       "created": created, "readonly": bool(readonly)})
        self._persist_api_tokens(tokens)
        self.logger.warning(
            f"Minted {'read-only ' if readonly else ''}API token '{name}' "
            f"for /api/v1 access")
        return {"success": True, "name": name, "token": raw,
                "created": created, "readonly": bool(readonly)}

    def revoke_api_token(self, name: str) -> dict:
        tokens = list(self._load_api_tokens())
        kept = [t for t in tokens if t["name"] != name]
        if len(kept) == len(tokens):
            return {"success": False, "error": f"Unknown token '{name}'"}
        self._persist_api_tokens(kept)
        self.logger.warning(f"Revoked API token '{name}'")
        return {"success": True}

    def list_api_tokens(self) -> list:
        """Public metadata only -- name, created, readonly; never the hash."""
        return [{"name": t["name"], "created": t.get("created"),
                 "readonly": bool(t.get("readonly"))}
                for t in self._load_api_tokens()]

    # -- bearer auth ------------------------------------------------- #

    def _bearer_token(self) -> str:
        auth_header = request.headers.get("Authorization", "")
        return auth_header[7:] if auth_header.startswith("Bearer ") else ""

    def _bearer_auth_kind(self) -> "str | None":
        """Classify this request's `Authorization: Bearer <secret>` header:
        'admin' (the admin password), 'token' (a full API token),
        'token_readonly' (a read-only API token), or None (no match)."""
        token = self._bearer_token()
        if self._check_admin_password(token):
            return "admin"
        entry = self._api_token_entry(token)
        if entry is None:
            return None
        return "token_readonly" if entry.get("readonly") else "token"

    def _check_bearer_auth(self) -> bool:
        """True if the bearer header carries the admin password OR any
        provisioned API token. For the /facade/* routes and the
        read/lifecycle /api/v1 routes -- external scripts (pyControl, a
        Matlab experiment controller) with no Socket.IO session to check
        via _is_authenticated/_require_auth. The read-only/full
        distinction is enforced in rest_api.py via _bearer_auth_kind."""
        return self._bearer_auth_kind() is not None

    def _check_admin_bearer(self) -> bool:
        """Stricter: the admin password ONLY, not an API token. Gates the
        /api/v1/tokens management routes, so a leaked scoped token cannot
        mint or revoke tokens."""
        return self._check_admin_password(self._bearer_token())


    def _is_authenticated(self) -> bool:
        """Whether the current Socket.IO connection (request.sid) has logged
        in. Gates every mutating/destructive handler."""
        return request.sid in self._authenticated_sids


    @staticmethod
    def _client_address() -> tuple[str, bool]:
        """(address, via_proxy) of the current request. Behind a reverse
        proxy (e.g. ``tailscale serve``) remote_addr is the proxy itself, so
        prefer the first X-Forwarded-For hop. Display only: LAN clients are
        trusted (see the threat model), so a spoofed header doesn't matter."""
        forwarded = request.headers.get("X-Forwarded-For", "")
        if forwarded:
            return forwarded.split(",")[0].strip(), True
        return request.remote_addr or "unknown", False

    @staticmethod
    def _client_id(sid: str) -> str:
        """A stable public id for a connection. Not the sid itself, which
        _authenticated_sids is keyed on."""
        return hashlib.sha256(sid.encode()).hexdigest()[:12]

    def _clients_payload(self) -> dict:
        with self._auth_lock:
            clients = [
                {"id": self._client_id(sid), "ip": c["ip"],
                 "via_proxy": c["via_proxy"], "since": c["since"],
                 "admin": sid in self._authenticated_sids}
                for sid, c in self._clients.items()]
        return {"clients": clients}

    def _broadcast_clients(self) -> None:
        self.socketio.emit("clients_update", self._clients_payload())

    def _controller_config_payload(self) -> dict:
        """facade.get_config() with frontend.custom_themes and
        frontend.custom_fonts populated from the on-disk ThemeStore and
        FontStore -- the frontend treats both lists as part of the config,
        but they're never persisted to active_config.json (see
        handle_save_controller_config, which strips them back out)."""
        config = self.facade.get_config()
        frontend = config.setdefault("frontend", {})
        frontend["custom_themes"] = self.theme_store.list()
        frontend["custom_fonts"] = self.font_store.list()
        return config


    def _require_auth(self, error_event: str, error_payload=None) -> bool:
        """Check auth for the current connection; emit an error and return
        False if not logged in. Call at the top of every handler that
        mutates state or takes a destructive/consequential action."""
        if self._is_authenticated():
            return True
        from flask_socketio import emit as _emit
        _emit(error_event, error_payload if error_payload is not None
              else {"error": "Login required for this action"})
        return False


    def _recording_module_ids(self, candidates=None) -> list:
        """Return the subset of *candidates* (default: all known modules) whose
        status is RECORDING. Used to reject config changes that would hit a
        module mid-recording -- the same protection save_module_config already
        applies per-module, extended to the fleet-wide apply/reset paths."""
        ids = candidates if candidates is not None else list(self.facade.get_modules().keys())
        return [mid for mid in ids if self.facade.is_module_recording(mid)]

    # Module types whose settings stay editable while they record: the DMX
    # lighting schedule runs the animals' day whatever is recording, and the
    # module logs each change in its session lighting CSV.
    CONFIG_EDITABLE_WHILE_RECORDING = frozenset({"dmx_lighting"})
    # dmx_lighting commands whose reply carries the lighting state.
    LIGHTING_COMMANDS = frozenset({"get_lighting_state", "set_override", "blackout",
                                   "test_strip", "clear_override"})

    def _config_locked_module_ids(self, candidates=None) -> list:
        """The recording modules among *candidates* whose config may not
        change now: every recording module except the types in
        CONFIG_EDITABLE_WHILE_RECORDING."""
        modules = self.facade.get_modules()

        def _type(mid):
            m = modules.get(mid) if isinstance(modules, dict) else None
            t = m.get("type") if isinstance(m, dict) else None
            return t if isinstance(t, str) else (mid.rsplit("_", 1)[0] if "_" in mid else mid)

        return [mid for mid in self._recording_module_ids(candidates)
                if _type(mid) not in self.CONFIG_EDITABLE_WHILE_RECORDING]

    def _reject_config_change_if_recording(self, candidates=None, module_id=None) -> bool:
        """If any target module is recording (and locked, see
        _config_locked_module_ids), emit module_config_error and return True
        (caller should return). Returns False when it's safe to proceed."""
        busy = self._config_locked_module_ids(candidates)
        if not busy:
            return False
        self.logger.warning(f"Rejected config change: modules recording: {busy}")
        from flask_socketio import emit as _emit
        _emit("module_config_error", {
            "module_id": module_id,
            "error": (
                "Cannot change settings while "
                + (", ".join(busy) if len(busy) <= 4 else f"{len(busy)} modules")
                + " recording — stop the session first."
            ),
        })
        return True


    _DOWNLOAD_TOKEN_TTL_SECS = 300

    def _issue_download_token(self) -> str:
        """Mint a short-lived token authorizing session-file downloads over
        plain HTTP GET. Must only be called from a handler already gated by
        _require_auth."""
        token = secrets.token_urlsafe(32)
        expires = time.time() + self._DOWNLOAD_TOKEN_TTL_SECS
        with self._download_token_lock:
            # Opportunistic cleanup so this dict doesn't grow unbounded on a
            # long-running controller -- cheap since it only iterates on
            # mint, not on every check.
            now = time.time()
            expired = [t for t, exp in self._download_tokens.items() if exp < now]
            for t in expired:
                del self._download_tokens[t]
            self._download_tokens[token] = expires
        return token


    def _check_download_token(self, token) -> bool:
        """Constant-time-ish validity check for a download token minted by
        _issue_download_token. Not consumed on use -- a single page visit
        can trigger several downloads (per-folder zips, the whole-session
        zip, individual files) within the same short window."""
        if not token:
            return False
        with self._download_token_lock:
            expires = self._download_tokens.get(token)
        return expires is not None and expires >= time.time()


    def _export_share_settings(self) -> tuple:
        """(share_ip, share_path, username, password) from export.* config."""
        get = self.config.get
        return (get("export.share_ip", ""),
                get("export.share_path", "controller_share"),
                get("export.share_username", ""),
                get("export.share_password", ""))

    def _probe_nas(self) -> dict:
        """Mount the export share, measure free space, and test writability.

        Returns a structured dict (never raises) so both _check_nas_free_space()
        (the scheduled-session preflight gate) and _run_nas_health_check() (the
        Storage page's periodic sampler) can share one implementation:

            {
              "configured": bool,          # a share_ip is set
              "reachable":  bool,          # the mount succeeded
              "writable":   bool | None,   # a probe file could be written
              "free_bytes":  int | None,
              "total_bytes": int | None,
              "error": str | None,         # low-level reason, user-facing
            }
        """
        import shutil as _shutil
        import subprocess
        import uuid as _uuid

        out = {"configured": False, "reachable": False, "writable": None,
               "free_bytes": None, "total_bytes": None, "error": None,
               "kind": "nas", "path": None}

        nas_ip = self.config.get("export.share_ip", "")
        if not nas_ip:
            return self._probe_local_share(out)
        out["configured"] = True

        _, share_path, username, password = self._export_share_settings()
        mount_point = Path("/mnt/nas_probe")
        try:
            mount_point.mkdir(parents=True, exist_ok=True)
            if mount_point.is_mount():
                unmount(mount_point, timeout=10)
            result = subprocess.run(
                cifs_mount_cmd(nas_ip, share_path, mount_point, username, password,
                               "nas-probe"),
                capture_output=True, text=True, timeout=15,
            )
            if result.returncode != 0:
                stderr = result.stderr.strip()
                if "Permission denied" in stderr or "error(13)" in stderr:
                    out["error"] = (f"NAS at {nas_ip} rejected the credentials — "
                                    "check share username/password in Settings")
                else:
                    out["error"] = (f"Cannot reach NAS at {nas_ip}: "
                                    f"{stderr or 'mount failed'}")
                return out

            out["reachable"] = True
            usage = _shutil.disk_usage(str(mount_point))
            out["free_bytes"] = usage.free
            out["total_bytes"] = usage.total

            probe = mount_point / f".saviour_probe_{_uuid.uuid4().hex}"
            try:
                probe.write_text("probe")
                probe.unlink()
                out["writable"] = True
            except Exception as e:
                out["writable"] = False
                out["error"] = f"NAS at {nas_ip} is mounted but not writable: {e}"
            return out
        except subprocess.TimeoutExpired:
            out["error"] = f"Timed out connecting to NAS at {nas_ip}"
            return out
        except Exception as e:
            out["error"] = f"NAS check failed: {e}"
            return out
        finally:
            unmount(mount_point, timeout=10)


    def _probe_local_share(self, out: dict) -> dict:
        """No external NAS: modules export to the controller's own share
        (export.mount_path), so measure that folder's filesystem. Used to
        report "unconfigured" and measure nothing, so the Storage page never
        showed the share's free space or built a history for it."""
        import shutil as _shutil
        import uuid as _uuid

        path = self.config.get("export.mount_path", "/home/pi/controller_share")
        out.update(configured=True, kind="local", path=path)
        if not os.path.isdir(path):
            out["error"] = f"Controller share folder {path} not found"
            return out
        out["reachable"] = True
        try:
            usage = _shutil.disk_usage(path)
            out["free_bytes"], out["total_bytes"] = usage.free, usage.total
        except OSError as e:
            out["error"] = f"Cannot measure {path}: {e}"
            return out
        probe = os.path.join(path, f".saviour_probe_{_uuid.uuid4().hex}")
        try:
            with open(probe, "w") as f:
                f.write("probe")
            os.remove(probe)
            out["writable"] = True
        except OSError as e:
            out["writable"] = False
            out["error"] = f"Controller share {path} is not writable: {e}"
        return out

    def _check_nas_free_space(self, probe: "dict | None" = None) -> "str | None":
        """Mount the NAS and check free space against nas_min_free_pct.

        Returns None if the share is reachable with sufficient space, or an
        error string for surfacing to the user.  Returns None immediately if no
        NAS IP is configured. Pass `probe` to reuse an existing _probe_nas()
        result instead of mounting again.
        """
        if probe is None:
            probe = self._probe_nas()
        if not probe["configured"]:
            return None
        if probe.get("kind") == "local" and not probe["reachable"]:
            # The controller's own share folder is missing: shown on the
            # Storage page, but not a reason to refuse a session (it never was).
            return None
        if probe["error"] and not probe["reachable"]:
            return probe["error"]

        total = probe["total_bytes"] or 0
        free = probe["free_bytes"] or 0
        free_pct = free / total * 100 if total else 100
        free_gb = free / 1_073_741_824
        min_free_pct = self.config.get("recording.nas_min_free_pct", 5)
        if free_pct < min_free_pct:
            where = "Controller share" if probe.get("kind") == "local" else "NAS"
            return (
                f"{where} has only {free_pct:.1f}% free ({free_gb:.1f} GB) — "
                f"need at least {min_free_pct}% before starting a new session"
            )
        if probe["writable"] is False:
            return probe["error"] or "NAS is mounted but not writable"
        return None


    def _try_write_metadata(self, session_name: str, metadata: dict) -> bool:
        """Attempt one write of session_metadata.json.  Returns True on success."""
        import subprocess

        nas_ip, share_path, username, password = self._export_share_settings()
        if nas_ip:
            mount_point = Path("/mnt/controller_export")
            try:
                mount_point.mkdir(parents=True, exist_ok=True)
                if mount_point.is_mount():
                    unmount(mount_point, timeout=10)
                result = subprocess.run(
                    cifs_mount_cmd(nas_ip, share_path, mount_point, username, password,
                                   "metadata"),
                    capture_output=True, text=True, timeout=15,
                )
                if result.returncode != 0:
                    self.logger.warning(
                        f"Metadata write: cannot mount NAS {nas_ip}: "
                        f"{result.stderr.strip() or 'mount failed'}"
                    )
                    return False
                share_dir = mount_point / session_name
                share_dir.mkdir(parents=True, exist_ok=True)
                with open(share_dir / "session_metadata.json", "w") as f:
                    json.dump(metadata, f, indent=2)
                self.logger.info(f"Wrote session_metadata.json for '{session_name}' to NAS {nas_ip}")
                return True
            except Exception as e:
                self.logger.warning(f"Metadata write failed for '{session_name}': {e}")
                return False
            finally:
                unmount(mount_point, timeout=10)
        else:
            share_dir = self.habitat_share_dir / session_name
            try:
                share_dir.mkdir(parents=True, exist_ok=True)
                share_dir.chmod(0o777)
                with open(share_dir / "session_metadata.json", "w") as f:
                    json.dump(metadata, f, indent=2)
                self.logger.info(f"Wrote session_metadata.json for '{session_name}'")
                return True
            except Exception as e:
                self.logger.warning(f"Metadata write failed for '{session_name}': {e}")
                return False

    def _retry_write_metadata(self, session_name: str, metadata: dict) -> None:
        """Background thread: retry session_metadata.json with exponential backoff.

        Attempts at 30 s, 1 min, 2 min, 5 min, then 10 min intervals.  Gives up
        after the final attempt and logs an error so the operator is aware.
        """
        for delay in (30, 60, 120, 300, 600):
            time.sleep(delay)
            self.logger.info(f"Retrying session_metadata.json write for '{session_name}'…")
            if self._try_write_metadata(session_name, metadata):
                return
        self.logger.error(
            f"Gave up writing session_metadata.json for '{session_name}' after all retries — "
            f"NAS may be permanently unavailable"
        )

    def _session_provenance(self, target: str) -> dict:
        """The software versions and module list a session started with
        (validation D3): the controller's version and, per module bound to
        *target*, its id, type, name, group, IP and version."""
        try:
            from src.__version__ import __version__ as version
        except Exception:
            version = "unknown"
        modules = []
        try:
            bound = self.facade.get_modules_by_target(target) or {}
        except Exception as e:
            self.logger.warning(f"Session metadata: module list unavailable: {e}")
            bound = {}
        for mid, m in sorted(bound.items()):
            m = m if isinstance(m, dict) else {}
            modules.append({k: m.get(k) for k in ("type", "name", "group", "ip",
                                                   "version", "build", "build_state")}
                           | {"id": mid})
        try:
            build = self.facade.build_sync.reference
        except Exception:  # noqa: BLE001
            build = None
        return {"software_version": version or "unknown",
                "software_build": build if isinstance(build, str) else None,
                "modules": modules}

    def _write_session_metadata(self, session_name: str, target: str) -> None:
        """Write session_metadata.json to the NAS or local share (with the
        session's protocol, when it has one).

        If the initial attempt fails (NAS temporarily unavailable), a background
        thread retries with exponential backoff.
        """
        from datetime import datetime

        metadata = {
            "session_name": session_name,
            "created_at": datetime.now(UTC).isoformat(),
            "target": target,
            **self.experiment_metadata,
        }
        protocol = self.facade.get_session_protocol(session_name)
        if protocol:
            metadata["protocol"] = protocol
        rig = self.facade.get_session_rig_check(session_name)
        if rig:
            metadata["rig_check"] = rig
        ephys = self.facade.get_session_ephys(session_name)
        if isinstance(ephys, dict):
            metadata["ephys"] = bool(ephys.get("ephys"))
            metadata["external_sync"] = ephys.get("external_sync")
            if ephys.get("wiring"):
                metadata["ephys_wiring"] = ephys["wiring"]
        quick_setup = self.facade.get_session_quick_setup(session_name)
        if quick_setup:
            metadata["quick_setup"] = quick_setup
        metadata.update(self._session_provenance(target))

        if not self._try_write_metadata(session_name, metadata):
            self.logger.warning(
                f"Initial metadata write failed for '{session_name}' — scheduling retries"
            )
            threading.Thread(
                target=self._retry_write_metadata,
                args=(session_name, metadata),
                daemon=True,
                name=f"metadata-retry-{session_name}",
            ).start()


    def register_additional_socketio_events(self, handler_func):
        """Allow extra socketio event handlers to be registered dynamically"""
        handler_func(self.socketio)


    # ------------------------------------------------------------------ #
    # "Compose aggregated video" page (src/controller/compose.py)        #
    # ------------------------------------------------------------------ #

    def _get_compose_worker(self):
        """Build the single-slot compose worker on first use."""
        if self._compose_worker is None:
            share = self.config.get("export.mount_path", "/home/pi/controller_share")

            def _busy():
                try:
                    return compose.any_session_busy_reason(
                        self.facade.get_recording_sessions(),
                        self.facade.get_export_queue(),
                    )
                except Exception:  # facade not ready / transient — don't block
                    return None

            self._compose_worker = compose.ComposeWorker(
                share_path=share,
                jobs_file=compose.JOBS_FILE,
                busy_check=_busy,
                on_update=lambda summary: self.socketio.emit(
                    "compose_job_update", summary
                ),
                logger=self.logger,
            )
        return self._compose_worker

    def _register_compose_events(self):
        @self.socketio.on("compose_session_video")
        def handle_compose_session_video(data=None):
            from flask_socketio import emit as _emit
            try:
                spec = compose.ComposeSpec.from_dict(data or {})
                job = self._get_compose_worker().submit(spec)
                _emit("compose_job_accepted", job.summary())
            except compose.ComposeError as exc:
                _emit("compose_job_rejected", {"error": str(exc)})
            except Exception as exc:  # noqa: BLE001
                self.logger.exception("compose submit failed")
                _emit("compose_job_rejected", {"error": f"internal error: {exc}"})

        @self.socketio.on("get_compose_jobs")
        def handle_get_compose_jobs(data=None):
            from flask_socketio import emit as _emit
            # Built on first ask, so the saved render history shows straight
            # after a restart, not only once something new is rendered.
            _emit("compose_jobs", {"jobs": self._get_compose_worker().list()})

        @self.socketio.on("delete_compose_job")
        def handle_delete_compose_job(data=None):
            from flask_socketio import emit as _emit
            if not self._require_auth("compose_job_rejected"):
                return
            data = data or {}
            try:
                self._get_compose_worker().delete(
                    data.get("job_id", ""), bool(data.get("delete_file")))
            except compose.ComposeError as exc:
                _emit("compose_job_rejected", {"error": str(exc)})
                return
            self.socketio.emit("compose_jobs", {"jobs": self._compose_worker.list()})

        @self.socketio.on("rerun_compose_job")
        def handle_rerun_compose_job(data=None):
            from flask_socketio import emit as _emit
            try:
                job = self._get_compose_worker().rerun((data or {}).get("job_id", ""))
                _emit("compose_job_accepted", job.summary())
            except compose.ComposeError as exc:
                _emit("compose_job_rejected", {"error": str(exc)})

        @self.socketio.on("compose_streams_info")
        def handle_compose_streams_info(data=None):
            from flask_socketio import emit as _emit
            share = self.config.get("export.mount_path", "/home/pi/controller_share")
            session_name = (data or {}).get("session_name", "")
            date_dir = (data or {}).get("date_dir") or None
            streams = (data or {}).get("streams") or None
            try:
                _emit("compose_streams_info",
                      compose.streams_info(share, session_name, date_dir, streams))
            except compose.ComposeError as exc:
                _emit("compose_streams_info",
                      {"session_name": session_name, "error": str(exc)})
            except Exception as exc:  # noqa: BLE001
                self.logger.exception("compose_streams_info failed")
                _emit("compose_streams_info",
                      {"session_name": session_name,
                       "error": f"internal error: {exc}"})

        @self.socketio.on("compose_layout_template")
        def handle_compose_layout_template(data=None):
            # A built-in starting layout for the editor (an old layout
            # keyword + audio arrangement), as a layout document.
            from flask_socketio import emit as _emit
            data = data or {}
            share = self.config.get("export.mount_path", "/home/pi/controller_share")
            reply = {"request_id": data.get("request_id")}
            try:
                reply["layout_doc"] = compose.layout_template(
                    share, data.get("session_name", ""), data.get("date_dir") or None,
                    template=str(data.get("template") or "auto"),
                    audio_mode=str(data.get("audio_mode") or "none"),
                    streams=data.get("streams") or None,
                    mics=data.get("mics") or None,
                    spectrogram=data.get("spectrogram") or None,
                    canvas=data.get("canvas") or None,
                    headstage=data.get("headstage") or None,
                )
            except compose.ComposeError as exc:
                reply["error"] = str(exc)
            except Exception as exc:  # noqa: BLE001
                self.logger.exception("compose_layout_template failed")
                reply["error"] = f"internal error: {exc}"
            _emit("compose_layout_template", reply)

        @self.socketio.on("cancel_compose_job")
        def handle_cancel_compose_job(data=None):
            from flask_socketio import emit as _emit
            job_id = (data or {}).get("job_id", "")
            worker = self._compose_worker
            ok = bool(worker and worker.cancel(job_id))
            _emit("compose_job_cancelled", {"job_id": job_id, "ok": ok})

        @self.socketio.on("compose_preview")
        def handle_compose_preview(data=None):
            # One composited frame, rendered off the socket thread by a
            # single PreviewQueue worker that keeps only each client's
            # latest request, and replied to that client alone (with its
            # request_id) rather than broadcast.
            def _render(spec_dict):
                import base64
                try:
                    spec = compose.ComposeSpec.from_dict(spec_dict or {})
                    result = compose.render_preview(
                        self.config.get(
                            "export.mount_path", "/home/pi/controller_share"
                        ),
                        spec,
                        rebuild=bool((spec_dict or {}).get("rebuild")),
                        logger=self.logger,
                        at_ns=_int_or_none((spec_dict or {}).get("preview_t_ns")),
                    )
                except compose.ComposeError as exc:
                    return {"error": str(exc)}
                # The whole frame, plus each tile's own pixels for the
                # layout editor (it draws them in their boxes).
                return {
                    "image": "data:image/png;base64,"
                    + base64.b64encode(result.png).decode(),
                    "tiles": {
                        tid: "data:image/jpeg;base64," + base64.b64encode(b).decode()
                        for tid, b in result.tiles.items()
                    },
                    "scale": result.scale,
                    "layout_doc": result.doc,
                    "t_ns": result.t_ns,
                }

            def _int_or_none(v):
                try:
                    return int(v) if v is not None else None
                except (TypeError, ValueError):
                    return None

            if self._compose_preview_queue is None:
                self._compose_preview_queue = compose.PreviewQueue(
                    _render,
                    lambda sid, payload: self.socketio.emit(
                        "compose_preview_ready", payload, room=sid),
                    logger=self.logger,
                )
            self._compose_preview_queue.submit(request.sid, data or {})

        # -- Post-Process: ephys (uploaded Open Ephys data in <session>/_ephys) --

        repo_root = os.path.dirname(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        )

        def _ephys_paths(session_name):
            """(session_dir, ephys_dir), or None for an unsafe name."""
            if not re.fullmatch(r"[A-Za-z0-9_\-]+", session_name or ""):
                return None
            share = self.config.get("export.mount_path",
                                    "/home/pi/controller_share")
            session_dir = os.path.join(share, session_name)
            return session_dir, os.path.join(session_dir, "_ephys")

        def _ephys_recordings(ephys_dir):
            from src.controller import ephys_data
            return (ephys_data.list_recordings(ephys_dir)
                    if os.path.isdir(ephys_dir) else [])

        def _run_ephys_job(event, session_name, cmd, stage, done_stage, name,
                           on_done=None):
            """Run a subprocess that prints a one-line JSON result
            (align_cli / ephys_accel) and report progress on `event`."""
            import shlex

            def _run():
                self.socketio.emit(event, {"session_name": session_name,
                                           "state": "running", "stage": stage})
                self.logger.info("%s: %s", name, shlex.join(cmd))
                try:
                    proc = subprocess.run(cmd, capture_output=True, text=True,
                                          timeout=1800, cwd=repo_root)
                except Exception as exc:  # noqa: BLE001
                    self.socketio.emit(event, {"session_name": session_name,
                                               "state": "error", "error": str(exc)})
                    return
                out = (proc.stdout or "").strip().splitlines()
                payload = {"session_name": session_name}
                try:
                    payload.update(json.loads(out[-1]) if out else {})
                except Exception:  # noqa: BLE001
                    payload["raw"] = (proc.stdout or "") + (proc.stderr or "")
                if proc.returncode == 0 and payload.get("ok"):
                    payload["state"] = "done"
                    payload["stage"] = done_stage(payload)
                    if on_done is not None:
                        try:
                            on_done(payload)
                        except Exception as exc:  # noqa: BLE001 -- never fails the job
                            self.logger.warning("%s on_done: %s", name, exc)
                else:
                    payload["state"] = "error"
                    payload.setdefault(
                        "error",
                        (proc.stderr or proc.stdout or f"{name} failed").strip()[-400:],
                    )
                self.socketio.emit(event, payload)

            threading.Thread(target=_run, daemon=True, name=name).start()

        @self.socketio.on("get_ephys_info")
        def handle_get_ephys_info(data=None):
            """What's uploaded for a session: its recordings (with AUX
            ports), which one matches the session, the clock model and any
            accelerometer results."""
            from flask_socketio import emit as _emit

            from src.controller import ephys_data
            session_name = (data or {}).get("session_name", "")
            paths = _ephys_paths(session_name)
            if paths is None:
                _emit("ephys_info", {"session_name": session_name,
                                     "error": "invalid session"})
                return
            session_dir, ephys_dir = paths
            info = {"session_name": session_name,
                    "uploaded": os.path.isdir(ephys_dir), "recordings": [],
                    "accel": {}}
            try:
                recs = _ephys_recordings(ephys_dir)
                info["recordings"] = [r.summary() for r in recs]
                if recs:
                    try:
                        rec, why = ephys_data.pick_recording(
                            recs, ephys_data.saviour_span(session_dir))
                        info["matched"] = {"rel": rec.rel, "reason": why}
                    except ephys_data.EphysSelectionError as exc:
                        info["matched"] = {"rel": None, "reason": str(exc)}
                model_path = os.path.join(ephys_dir, "model.json")
                if os.path.exists(model_path):
                    with open(model_path, encoding="utf-8") as f:
                        m = json.load(f)
                    info["model"] = {k: m.get(k) for k in (
                        "r2", "residual_max_ms", "drift_ms", "edges_used",
                        "oe_recording", "pc_clock_offset_s", "pin_number")}
                    # When it was fitted, for the Post-Process job list.
                    info["model"]["fitted_at"] = os.path.getmtime(model_path)
                accel_root = os.path.join(ephys_dir, "accel")
                if os.path.isdir(accel_root):
                    for port in sorted(os.listdir(accel_root)):
                        sp = os.path.join(accel_root, port, "summary.json")
                        if os.path.exists(sp):
                            with open(sp, encoding="utf-8") as f:
                                info["accel"][port] = json.load(f)
                            if isinstance(info["accel"][port], dict):
                                info["accel"][port]["processed_at"] = os.path.getmtime(sp)
            except Exception as exc:  # noqa: BLE001 -- shown in the panel
                self.logger.warning("get_ephys_info %s: %s", session_name, exc)
                info["error"] = f"{type(exc).__name__}: {exc}"
            _emit("ephys_info", info)

        @self.socketio.on("run_ephys_align")
        def handle_run_ephys_align(data=None):
            if not self._require_auth("session_error",
                                      {"error": "Login required for this action"}):
                return
            data = data or {}
            session_name = data.get("session_name", "")
            paths = _ephys_paths(session_name)

            def _err(msg):
                self.socketio.emit("ephys_align_update",
                                   {"session_name": session_name,
                                    "state": "error", "error": msg})

            if paths is None:
                return _err("invalid session")
            session_dir, ephys_dir = paths
            if not os.path.isdir(ephys_dir):
                return _err("no uploaded ephys dataset")
            cli = os.path.join(repo_root, "tools", "ephys", "align_cli.py")
            # env2 carries pandas (the align tool needs it); fall back to
            # whatever's running this process.
            env2_py = os.path.join(repo_root, "env2", "bin", "python")
            py = env2_py if os.path.exists(env2_py) else sys.executable
            cmd = [py, cli, "--oe", ephys_dir, "--session", session_dir]
            recording = data.get("recording")
            if recording:
                if recording not in {r.rel for r in _ephys_recordings(ephys_dir)}:
                    return _err("unknown recording")
                cmd += ["--recording", recording]
            if data.get("pin") not in (None, ""):
                try:
                    cmd += ["--pin", str(int(data["pin"]))]
                except (TypeError, ValueError):
                    return _err("invalid pin")

            def _done(p):
                off = p.get("pc_clock_offset_s")
                return (f"R2 {p.get('r2', 0):.9f}, residual max "
                        f"{p.get('residual_max_ms', '?')} ms"
                        + (f", ephys PC clock {off:+.1f} s" if off is not None else ""))

            def _record(p):
                """The alignment worked, so the sync line reached the
                acquisition system: note it on the session's sync module(s)
                (plans/ttl-applications-ephys-sync.md)."""
                wiring = (self.facade.get_session_ephys(session_name) or {}).get("wiring")
                for w in wiring or []:
                    if w.get("application") == "ephys_sync":
                        self.facade.record_ttl_alignment(
                            w["module_id"], session_name, p.get("pin_number"), p)
                self.facade.broadcast_ttl_lines()

            _run_ephys_job("ephys_align_update", session_name, cmd,
                           "fitting model", _done, "ephys-align", on_done=_record)

        @self.socketio.on("run_ephys_accel")
        def handle_run_ephys_accel(data=None):
            """Process one headstage's accelerometer (src/controller/
            ephys_accel.py) into <session>/_ephys/accel/<port>/."""
            if not self._require_auth("session_error",
                                      {"error": "Login required for this action"}):
                return
            data = data or {}
            session_name = data.get("session_name", "")
            paths = _ephys_paths(session_name)

            def _err(msg):
                self.socketio.emit("ephys_accel_update",
                                   {"session_name": session_name,
                                    "state": "error", "error": msg})

            if paths is None:
                return _err("invalid session")
            session_dir, ephys_dir = paths
            recs = _ephys_recordings(ephys_dir)
            if not recs:
                return _err("no uploaded ephys recording")
            cmd = [sys.executable, "-m", "src.controller.ephys_accel",
                   "--ephys", ephys_dir, "--session", session_dir]
            recording = data.get("recording")
            if recording:
                if recording not in {r.rel for r in recs}:
                    return _err("unknown recording")
                cmd += ["--recording", recording]
            port = data.get("port")
            if port:
                if not re.fullmatch(r"[A-Z]\d{0,2}", str(port)):
                    return _err("invalid port")
                cmd += ["--port", str(port)]

            def _done(p):
                cal = p.get("calibration")
                return ("aligned to session time" if p.get("aligned")
                        else "ephys time only (no matching clock model)") + (
                    f"; {cal} calibration" if cal else "")

            _run_ephys_job("ephys_accel_update", session_name, cmd,
                           "reading accelerometer", _done, "ephys-accel")

        @self.socketio.on("get_ephys_accel_plot")
        def handle_get_ephys_accel_plot(data=None):
            from flask_socketio import emit as _emit
            data = data or {}
            session_name = data.get("session_name", "")
            port = str(data.get("port", ""))
            paths = _ephys_paths(session_name)
            reply = {"session_name": session_name, "port": port}
            if paths is None or not re.fullmatch(r"[A-Z]\d{0,2}", port):
                _emit("ephys_accel_plot", {**reply, "error": "invalid request"})
                return
            path = os.path.join(paths[1], "accel", port, "plot.json")
            try:
                with open(path, encoding="utf-8") as f:
                    reply["plot"] = json.load(f)
            except (OSError, ValueError) as exc:
                reply["error"] = f"no accelerometer plot: {exc}"
            _emit("ephys_accel_plot", reply)


    # ------------------------------------------------------------------ #
    # Sync-quality validation (src/controller/framesync_check.py)        #
    # ------------------------------------------------------------------ #

    def _framesync_thresholds(self) -> dict:
        """DEFAULT_THRESHOLDS with any config.recording.* overrides on top."""
        rec = self.config.get("recording", {}) or {}
        return {
            k: rec.get(k, v)
            for k, v in framesync_check.DEFAULT_THRESHOLDS.items()
        }

    def _get_framesync_worker(self):
        """Build the single-slot framesync-check worker on first use.

        Instantiated on first submit (auto-trigger from
        Recording._monitor_sessions via the facade, or the manual
        recheck_framesync event) so no thread starts before the app serves.
        """
        if self._framesync_worker is None:
            share = self.config.get(
                "export.mount_path", "/home/pi/controller_share"
            )
            self._framesync_worker = framesync_check.SyncCheckWorker(
                share_path=share,
                thresholds_provider=self._framesync_thresholds,
                on_update=lambda s: self.socketio.emit("framesync_job_update", s),
                on_result=lambda sn, scope, dd, v, rr:
                    self.facade.apply_framesync_verdict(sn, scope, dd, v, rr),
                logger=self.logger,
            )
        return self._framesync_worker

    def _register_framesync_events(self):
        @self.socketio.on("recheck_framesync")
        def handle_recheck_framesync(data=None):
            from flask_socketio import emit as _emit
            data = data or {}
            try:
                job = self._get_framesync_worker().submit({
                    "session_name": data.get("session_name", ""),
                    "date_dir": data.get("date_dir") or None,
                    "scope": data.get("scope")
                    or ("day" if data.get("date_dir") else "session"),
                    "reason": "manual",
                })
                _emit("framesync_job_accepted", job.summary())
            except framesync_check.SyncCheckError as exc:
                _emit("framesync_job_rejected", {"error": str(exc)})
            except Exception as exc:  # noqa: BLE001
                self.logger.exception("recheck_framesync failed")
                _emit("framesync_job_rejected",
                      {"error": f"internal error: {exc}"})

        @self.socketio.on("get_framesync_jobs")
        def handle_get_framesync_jobs(data=None):
            from flask_socketio import emit as _emit
            worker = self._framesync_worker
            _emit("framesync_jobs", {"jobs": worker.list() if worker else []})


    def _dashboard_views_payload(self) -> dict:
        """The full Saved Views state broadcast to clients: every stored view
        plus which id (if any) is the default."""
        return {
            "views": self.view_store.list(),
            "default_id": self.view_store.get_default_id(),
        }

    def _register_dashboard_view_events(self):
        @self.socketio.on("get_dashboard_views")
        def handle_get_dashboard_views(data=None):
            self.socketio.emit("dashboard_views", self._dashboard_views_payload(),
                               room=request.sid)

        @self.socketio.on("save_dashboard_view")
        def handle_save_dashboard_view(data):
            if not self._require_auth("dashboard_view_error",
                                      {"error": "Login required for this action"}):
                return
            try:
                saved = self.view_store.save(data or {})
            except ViewError as e:
                self.socketio.emit("dashboard_view_error", {"error": str(e)},
                                   room=request.sid)
                return
            # Ack to the saver (so it can adopt a server-assigned id), then
            # broadcast the new full list to every open dashboard.
            self.socketio.emit("dashboard_view_saved", {"view": saved},
                               room=request.sid)
            self.socketio.emit("dashboard_views", self._dashboard_views_payload())

        @self.socketio.on("delete_dashboard_view")
        def handle_delete_dashboard_view(data):
            if not self._require_auth("dashboard_view_error",
                                      {"error": "Login required for this action"}):
                return
            try:
                self.view_store.delete((data or {}).get("id", ""))
            except ViewError as e:
                self.socketio.emit("dashboard_view_error", {"error": str(e)},
                                   room=request.sid)
                return
            self.socketio.emit("dashboard_views", self._dashboard_views_payload())

        @self.socketio.on("set_default_dashboard_view")
        def handle_set_default_dashboard_view(data):
            if not self._require_auth("dashboard_view_error",
                                      {"error": "Login required for this action"}):
                return
            try:
                self.view_store.set_default_id((data or {}).get("id", ""))
            except ViewError as e:
                self.socketio.emit("dashboard_view_error", {"error": str(e)},
                                   room=request.sid)
                return
            self.socketio.emit("dashboard_views", self._dashboard_views_payload())


    def notify_module_update(self):
        """Function that can be used externally by controller.py to notify frontend when modules updated"""
        modules = self.facade.get_modules()
        self.socketio.emit('module_update', {"modules": modules}) # Use socketio.emit instead of individual handlers to ensure proper context


    def _emit_rig_check(self, room=None) -> None:
        try:
            result = self.facade.get_rig_check()
        except Exception as e:
            self.logger.warning(f"rig check failed: {e}")
            return
        if not isinstance(result, dict):
            return
        if room is None:
            self.socketio.emit("rig_check", result)
        else:
            self.socketio.emit("rig_check", result, room=room)


    def push_module_update(self, modules: dict):
        self.socketio.emit('modules_update', modules)
        self._publish_api_event("modules", {"modules": modules})


    def _first_run_state(self) -> dict:
        """Whether the web UI should open its first-run setup modal, plus the
        context it needs (current name/location to pre-fill, and the
        provisioned controller type to check the built frontend against)."""
        sentinel = _read_first_run_sentinel()
        if sentinel is None:
            # The steady state -- return early without a config fetch (this
            # runs on every websocket connect).
            return {"needed": False}
        cfg = self.facade.get_config() if self.facade else {}
        controller_cfg = cfg.get("controller", {}) if isinstance(cfg, dict) else {}
        return {
            "needed": True,
            "reason": sentinel.get("reason"),
            "provisioned_type": sentinel.get("type") or _provisioned_device_type(),
            "name": controller_cfg.get("name", ""),
            "location": controller_cfg.get("location", ""),
        }


    def _register_routes(self):
        # Serve React app. Must use the <path:path> converter (matches
        # slashes), not <path> (single segment only) -- otherwise a direct
        # load/refresh on a multi-segment client-side route (e.g.
        # /recording/sessions/<name>) 404s instead of falling through to
        # index.html for react-router to handle.
        @self.app.route("/", defaults={"path": ""})
        @self.app.route("/<path:path>")
        def serve(path):
            self.logger.info(f"Received request to access {path}")
            static_folder = self.app.static_folder
            file_path = os.path.join(static_folder, path)

            if os.path.exists(file_path) and not os.path.isdir(file_path):
                # If it's a real file, serve it
                return send_from_directory(static_folder, path)

            return send_from_directory(self.app.static_folder, "index.html")


    def _register_socketio_events(self):
        # Single source of truth for the running version — reads __version__.py
        # which is updated by the pre-commit hook and travels inside ZIP deploys.
        # git describe is NOT used because .git is excluded from rsync, so it
        # is stale on any device updated via the ZIP mechanism.
        _VERSION_FILE = "/usr/local/src/saviour/src/__version__.py"

        def _read_running_version() -> str:
            try:
                import re as _re
                with open(_VERSION_FILE) as _vf:
                    _m = _re.search(r'__version__\s*=\s*["\']([^"\']+)["\']', _vf.read())
                    if _m:
                        return _m.group(1)
            except Exception:
                pass
            return "unknown"

        # WebSocket event handlers - for use by the web interface
        @self.socketio.on('connect')
        def handle_connect(auth=None):
            client_ip, via_proxy = self._client_address()
            self.logger.info(f"Client connected from {client_ip}")

            # Silently re-authenticate a returning connection that already
            # has a remembered password (e.g. a reconnect after a network
            # blip) -- no explicit "login" event needed for this path, since
            # the frontend already knows it was logged in and just wants the
            # new connection to carry the same privilege.
            is_admin = bool(auth) and self._check_admin_password(auth.get("password"))
            with self._auth_lock:
                if is_admin:
                    self._authenticated_sids.add(request.sid)
                self._clients[request.sid] = {
                    "ip": client_ip, "via_proxy": via_proxy, "since": time.time()}

            # Send initial module list -- event name/payload shape must match
            # what useModules.js listens for (modules_update, raw dict), the
            # same as the 'get_modules' handler, so a reconnect refreshes the
            # client's module/readiness state.
            modules = self.facade.get_modules()
            # Only the ids: the full dicts carry each module's config,
            # including export.share_password.
            self.logger.info(
                f"Sending {len(modules)} modules to new client: {sorted(modules)}")
            # Every emit here names the new client's sid: since
            # python-socketio 5.18 a broadcast from inside the connect
            # handler no longer reaches the client that is connecting.
            self.socketio.emit('modules_update', modules, room=request.sid)

            # Send current experiment name to new client
            if self.current_experiment_name:
                self.socketio.emit('experiment_name_update', {"experiment_name": self.current_experiment_name},
                                   room=request.sid)
                self.logger.info(f"Sent current experiment name to new client: {self.current_experiment_name}")

            # First-run setup: a freshly (re)configured controller has a
            # sentinel from saviour-config; tell this client so it can open
            # the setup modal without having to poll for it.
            self.socketio.emit("first_run_state", self._first_run_state(),
                               room=request.sid)

            self.socketio.emit("client_self", {"id": self._client_id(request.sid)},
                               room=request.sid)
            self._emit_rig_check(room=request.sid)
            payload = self._clients_payload()
            self.socketio.emit("clients_update", payload, room=request.sid)
            self.socketio.emit("clients_update", payload, skip_sid=request.sid)


        @self.socketio.on('get_rig_check')
        def handle_get_rig_check(data=None):
            """Expected-vs-present hardware (rig_check.py); also pushed as
            `rig_check` whenever it changes."""
            self._emit_rig_check(room=request.sid)


        @self.socketio.on('add_rig_expected_item')
        def handle_add_rig_expected_item(data=None):
            """Quick setup: append one item to `rig.expected` (admin)."""
            if not self._require_auth("rig_expected_error"):
                return
            from src.controller.rig_check import RigProfileError
            item = (data or {}).get("item") if isinstance(data, dict) else None
            try:
                entry = self.facade.add_rig_expected_item(item)
            except RigProfileError as e:
                self.socketio.emit("rig_expected_error", {"error": str(e)},
                                   room=request.sid)
                return
            self.logger.info(f"Rig expected item added: {entry}")
            self.socketio.emit("rig_expected_added", {"item": entry}, room=request.sid)
            self.socketio.emit("controller_config_response",
                               {"config": self._controller_config_payload()})
            self._emit_rig_check()


        @self.socketio.on('get_rig_defaults')
        def handle_get_rig_defaults(data=None):
            """The variant's shipped `rig` section, for the Rig tab's
            "Reset to defaults"."""
            self.socketio.emit("rig_defaults", self.facade.get_rig_defaults(),
                               room=request.sid)


        @self.socketio.on('disconnect')
        def handle_disconnect():
            self.logger.info("Client disconnected")
            with self._auth_lock:
                self._authenticated_sids.discard(request.sid)
                self._clients.pop(request.sid, None)
            self._broadcast_clients()


        @self.socketio.on('get_clients')
        def handle_get_clients(data=None):
            self.socketio.emit("client_self", {"id": self._client_id(request.sid)},
                               room=request.sid)
            self.socketio.emit("clients_update", self._clients_payload(),
                               room=request.sid)


        @self.socketio.on('get_module_types')
        def handle_get_module_types(data=None):
            """Module types a module can be changed to (the actions menu's
            Change type), from this checkout's src/modules/variants."""
            self.socketio.emit("module_types", {"types": list_module_types()},
                               room=request.sid)

        @self.socketio.on('send_command')
        def handle_command(data):
            """
            Handle command from frontend.
            Command will be formatted as command_name param1=value1 param2=value2 etc
            For example, start_streaming client_ip=192.168.0.55 port=8080
            Communication manager will format this as cmd/<module_id> <command_name> <param1=value1> <param2=value2> etc

            Args:
                command (json): The command received from the frontend. Should contain type, module_id (may be "all" or a specific module), and params field
            """
            if not self._require_auth("auth_required"):
                return
            try:
                command = data.get('type')
                module_id = data.get('module_id')
                params = data.get('params', {})

                # A rig variant may gate or take over a command (APA: manual
                # shocks are refused while the rig is disarmed).
                if self.handle_special_command(module_id, command, params):
                    return

                # Sync pulses fire a buzzer (25 kHz: in rodents' best hearing
                # range) into a running session; only the deliberate REST
                # route (POST /api/v1/sessions/<name>/sync_pulses) may.
                if command == "sync_pulses":
                    self.logger.warning(
                        f"Refused sync_pulses for {module_id} from the web UI")
                    self.socketio.emit("command_refused", {
                        "module_id": module_id, "command": command,
                        "message": "Sync pulses run only through the REST API "
                                   "(docs/AV_SYNC_TEST.md)"}, room=request.sid)
                    return

                if command == "start_recording":
                    params["experiment_name"] += ("-" + timestamps.stamp())

                # Broadcast to every connected module when module_id is "all"
                if module_id == "all":
                    for mid in list(self.facade.get_modules().keys()):
                        self.facade.send_command(mid, command, params)
                else:
                    self.facade.send_command(module_id, command, params)

            except Exception as e:
                self.logger.error(f"Error handling command: {e!s}")
                self.socketio.emit('error', {'message': str(e)})


        # Test routine across the rig (Protocols page): every module named
        # runs its part of the protocol from one start time, a little ahead
        # on the controller's clock (the PTP grandmaster), so TTL edges and
        # sounds land together as they would in a recording.
        PROTOCOL_TEST_LEAD_S = 1.0

        @self.socketio.on("test_protocol_rig")
        def handle_test_protocol_rig(data):
            if not self._require_auth("auth_required"):
                return
            data = data or {}
            protocol = data.get("protocol")
            module_ids = [m for m in (data.get("module_ids") or []) if isinstance(m, str)]
            if not isinstance(protocol, dict) or not module_ids:
                self.socketio.emit("error", {"message": "test_protocol_rig needs a protocol and modules"},
                                   room=request.sid)
                return
            start_at = time.time() + PROTOCOL_TEST_LEAD_S
            for mid in module_ids:
                self.facade.send_command(mid, "test_protocol",
                                         {"protocol": protocol, "start_at": start_at})

        @self.socketio.on("stop_protocol_test_rig")
        def handle_stop_protocol_test_rig(data):
            if not self._require_auth("auth_required"):
                return
            for mid in [m for m in ((data or {}).get("module_ids") or []) if isinstance(m, str)]:
                self.facade.send_command(mid, "stop_protocol_test", {})

        @self.socketio.on("start_recording")
        def start_recording(data):
            """
            Start a new recording session.

            """
            if not self._require_auth("auth_required"):
                return
            try:
                self.logger.info(f"Start recording called with {data}")
                target = data.get("target")
                session_name = data.get("session_name")
                duration = data.get("duration")
                self.facade.start_recording(target, session_name, duration)
            except Exception as e:
                self.logger.error(f"Error starting recording: {e!s}")
                self.socketio.emit('error', {'message': str(e)})

        @self.socketio.on("stop_recording")
        def stop_recording(data):
            if not self._require_auth("auth_required"):
                return
            try:
                target = data.get("target")
                self.facade.stop_recording(target)
            except Exception as e:
                self.logger.error(f"Error stopping recording: {e!s}")
                self.socketio.emit('error', {'message': str(e)})


        """ Get Modules """
        @self.socketio.on('get_modules')
        def handle_module_update():
            """Handle request for module data"""
            # Get current modules from callback
            modules = self.facade.get_modules()
            self.logger.info(f"{len(modules)} modules connected")

            # Send module update to all clients
            self.socketio.emit('modules_update', modules)
            self.logger.info(
                f"Sent module update to all clients: {sorted(modules)}")


        @self.socketio.on("check_ready")
        def handle_check_ready(data):
            if not self._require_auth("auth_required"):
                return
            data = data if isinstance(data, dict) else {}
            target = data.get("target")
            # An explicit module list (a pending session's own modules, which
            # can differ from its target after editing) wins over the target.
            if isinstance(data.get("modules"), list):
                known = self.facade.get_modules_by_target("all")
                modules = [str(m) for m in data["modules"] if str(m) in known]
                explicit = True
            else:
                modules = list(self.facade.get_modules_by_target(target).keys())
                explicit = False
            # get_health is a cheap in-memory read on the module side — fire it at
            # every module immediately, no staggering needed.
            for mid in modules:
                self.facade.send_command(mid, "get_health", {})
            # validate_readiness makes each module mount+write+unmount against the
            # shared export share (module.py's _check_export()). Dispatching that
            # to every module within the same instant is a thundering herd against
            # the NAS's SMB server (a 20-module fleet mostly failed readiness with
            # I/O error / device busy against a healthy share). Stagger dispatch
            # to spread the mount/write/unmount cycles out.
            _READINESS_STAGGER_S = 0.3
            for i, mid in enumerate(modules):
                if i > 0:
                    self.socketio.sleep(_READINESS_STAGGER_S)
                self.facade.send_command(mid, "validate_readiness", {})
            # Yield to let get_health responses arrive and update the health cache
            # before running the PTP check.  get_health is an in-memory read on the
            # module side; ZMQ round-trip on a PoE LAN is < 5 ms, so 750 ms is ample.
            self.socketio.sleep(0.75)
            ptp = self.facade.check_ptp_sync(target, modules if explicit else None)
            self.socketio.emit("ptp_sync_status", ptp)


        @self.socketio.on('get_sessions')
        def handle_get_sessions():
            sessions = self.facade.get_recording_sessions()
            self.logger.info(f"{len(sessions)} recording sessions")

            serializable_sessions = {k: asdict(v) for k, v in sessions.items()}

            self.socketio.emit("sessions_update", serializable_sessions)
            self.logger.info(f"Send sessions to clients: {serializable_sessions}")

        @self.socketio.on('get_session_log')
        def handle_get_session_log(data=None):
            from flask_socketio import emit as _emit
            session_name = (data or {}).get('session_name', '')
            if not session_name:
                _emit('session_log_response', {'session_name': '', 'lines': []})
                return
            mount = self.config.get("export.mount_path", "/home/pi/controller_share")
            log_path = os.path.join(mount, session_name, "session_events.log")
            try:
                with open(log_path) as f:
                    lines = [l.rstrip() for l in f.readlines()]
                total = len(lines)
                tail = lines[-200:]
                _emit('session_log_response', {
                    'session_name': session_name,
                    'lines': tail,
                    'total': total,
                    'truncated': total > 200,
                })
            except FileNotFoundError:
                _emit('session_log_response', {'session_name': session_name, 'lines': []})
            except Exception as e:
                _emit('session_log_response', {'session_name': session_name, 'lines': [], 'error': str(e)})


        @self.socketio.on("get_sessions_size")
        def handle_get_sessions_size(data=None):
            """Total bytes on the share per session, for the session list's
            selection bar. {names: [...]} -> sessions_size_response
            {sizes: {name: bytes}}; unknown/invalid names report 0."""
            import re

            from flask_socketio import emit as _emit
            names = (data or {}).get("names") or []
            share = self.config.get("export.mount_path", "/home/pi/controller_share")
            sizes = {}
            for name in names[:_MAX_SIZE_SESSIONS]:
                if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_\-]+", name):
                    continue
                total = 0
                for root, _dirs, filenames in os.walk(os.path.join(share, name)):
                    for fn in filenames:
                        try:
                            total += os.path.getsize(os.path.join(root, fn))
                        except OSError:
                            pass
                sizes[name] = total
            _emit("sessions_size_response", {"sizes": sizes})

        _MAX_SIZE_SESSIONS = 500

        @self.socketio.on("get_session_file_info")
        def handle_get_session_file_info(data=None):
            import re

            from flask_socketio import emit as _emit
            session_name = (data or {}).get("session_name", "")
            if not re.fullmatch(r"[A-Za-z0-9_\-]+", session_name):
                _emit("session_file_info_response", {"session_name": session_name, "error": "invalid name"})
                return
            share = self.config.get("export.mount_path", "/home/pi/controller_share")
            session_dir = os.path.join(share, session_name)
            if not os.path.isdir(session_dir):
                _emit("session_file_info_response", {
                    "session_name": session_name,
                    "dir": session_dir,
                    "files": [],
                    "total_bytes": 0,
                })
                return
            files = []
            total = 0
            for root, dirs, filenames in os.walk(session_dir):
                dirs.sort()
                for fn in sorted(filenames):
                    full = os.path.join(root, fn)
                    try:
                        sz = os.path.getsize(full)
                    except OSError:
                        sz = 0
                    rel = os.path.relpath(full, session_dir)
                    files.append({"name": fn, "path": rel, "size_bytes": sz})
                    total += sz
            _emit("session_file_info_response", {
                "session_name": session_name,
                "dir": session_dir,
                "files": files,
                "total_bytes": total,
            })

        _MAX_ZIP_SESSIONS = 500

        def _stream_zip_response(dir_path, zip_filename: str):
            """Stream a ZIP of every file under dir_path (built incrementally
            in a background thread via _QueueStream, not buffered in memory
            or on disk first) as a Flask response. Shared by the whole-
            session zip, the per-folder zip and the multi-session zip --
            same shape, only the roots and the download filename differ.

            dir_path is one directory (entries relative to it), or a list
            of (directory, prefix) pairs, each directory's entries going
            under its prefix/ in the archive."""
            roots = ([(dir_path, "")] if isinstance(dir_path, str)
                     else list(dir_path))
            q = _queue.SimpleQueue()

            def _build():
                root_dir = None
                try:
                    with zipfile.ZipFile(_QueueStream(q), 'w', zipfile.ZIP_STORED, allowZip64=True) as zf:
                        for root_dir, prefix in roots:
                            for root, dirs, filenames in os.walk(root_dir):
                                dirs.sort()
                                for fn in sorted(filenames):
                                    full = os.path.join(root, fn)
                                    rel = os.path.relpath(full, root_dir)
                                    if prefix:
                                        rel = f"{prefix}/{rel.replace(os.sep, '/')}"
                                    zf.write(full, rel)
                except Exception as e:
                    self.logger.error(f"ZIP stream error for '{root_dir}': {e}")
                finally:
                    q.put(None)

            threading.Thread(target=_build, daemon=True).start()

            def _generate():
                while (chunk := q.get()) is not None:
                    yield chunk

            return self.app.response_class(
                _generate(),
                mimetype="application/zip",
                headers={
                    "Content-Disposition": f'attachment; filename="{zip_filename}"',
                    "X-Accel-Buffering": "no",
                },
            )

        @self.app.route("/api/sessions/<session_name>/download/<path:filename>")
        def download_session_file(session_name, filename):
            if not self._check_download_token(request.args.get("token")):
                return "Unauthorized -- request a download token first", 401
            import re
            if not re.fullmatch(r"[A-Za-z0-9_\-]+", session_name):
                return "Invalid session name", 400
            share = os.path.realpath(self.config.get("export.mount_path", "/home/pi/controller_share"))
            session_dir = os.path.realpath(os.path.join(share, session_name))
            if not session_dir.startswith(share + os.sep):
                return "Forbidden", 403
            safe_path = os.path.realpath(os.path.join(session_dir, filename))
            if not safe_path.startswith(session_dir + os.sep):
                return "Forbidden", 403
            if os.path.isdir(safe_path):
                # A folder in the file-tree browser (e.g. a date or module
                # folder) -- zip that subtree rather than 404ing. Named
                # session-folder.zip (not just folder.zip) since multiple
                # sessions can have same-named module subfolders and the
                # browser would otherwise show several indistinguishable
                # download filenames.
                zip_name = f"{session_name}-{'-'.join(filename.rstrip('/').split('/'))}.zip"
                return _stream_zip_response(safe_path, zip_name)
            if not os.path.isfile(safe_path):
                return "Not found", 404
            return send_file(safe_path, as_attachment=True, download_name=os.path.basename(safe_path))

        @self.app.route("/api/sessions/<session_name>/download")
        def download_session_zip(session_name):
            if not self._check_download_token(request.args.get("token")):
                return "Unauthorized -- request a download token first", 401
            import re
            if not re.fullmatch(r"[A-Za-z0-9_\-]+", session_name):
                return "Invalid session name", 400
            share = os.path.realpath(self.config.get("export.mount_path", "/home/pi/controller_share"))
            session_dir = os.path.realpath(os.path.join(share, session_name))
            if not session_dir.startswith(share + os.sep):
                return "Forbidden", 403
            if not os.path.isdir(session_dir):
                return "Not found", 404
            return _stream_zip_response(session_dir, f"{session_name}.zip")

        @self.app.route("/api/sessions/zip")
        def download_sessions_zip():
            """Several sessions as one streamed zip, each under its own
            top-level folder -- the session list's tick-to-download
            (docs/CHANGELOG.md, "Session list grouped by day"). ?names=a,b,c.
            Sessions with no folder on the share are skipped; 404 if none
            has one."""
            if not self._check_download_token(request.args.get("token")):
                return "Unauthorized -- request a download token first", 401
            import re
            names = [n for n in (request.args.get("names") or "").split(",") if n]
            names = list(dict.fromkeys(names))          # dedupe, keep order
            if not names:
                return "No sessions given", 400
            if len(names) > _MAX_ZIP_SESSIONS:
                return f"At most {_MAX_ZIP_SESSIONS} sessions per download", 400
            if not all(re.fullmatch(r"[A-Za-z0-9_\-]+", n) for n in names):
                return "Invalid session name", 400
            share = os.path.realpath(self.config.get("export.mount_path", "/home/pi/controller_share"))
            roots = []
            for name in names:
                session_dir = os.path.realpath(os.path.join(share, name))
                if not session_dir.startswith(share + os.sep):
                    return "Forbidden", 403
                if os.path.isdir(session_dir):
                    roots.append((session_dir, name))
            if not roots:
                return "Not found", 404
            stamp = timestamps.stamp()
            return _stream_zip_response(
                roots, f"saviour-{len(roots)}-sessions-{stamp}.zip")

        @self.app.route("/api/ephys/upload", methods=["POST"])
        def upload_ephys_dataset():
            """Multipart upload of an Open Ephys recording for a session,
            stored at <share>/<session>/_ephys/ for the Post-Process page's
            ephys-alignment job. Same short-lived token auth as the file
            downloads."""
            if not self._check_download_token(request.args.get("token")):
                return "Unauthorized -- request a token first", 401
            import re
            session_name = request.args.get("session", "")
            if not re.fullmatch(r"[A-Za-z0-9_\-]+", session_name):
                return "Invalid session", 400
            share = os.path.realpath(
                self.config.get("export.mount_path", "/home/pi/controller_share")
            )
            dest_root = os.path.realpath(
                os.path.join(share, session_name, "_ephys")
            )
            if not dest_root.startswith(share + os.sep):
                return "Forbidden", 403
            files = request.files.getlist("files")
            if not files:
                return "No files", 400
            written = 0
            total = 0
            for f in files:
                rel = (f.filename or "").replace("\\", "/").lstrip("/")
                if not rel or ".." in rel.split("/"):
                    continue
                target = os.path.realpath(os.path.join(dest_root, rel))
                if not target.startswith(dest_root + os.sep) and target != dest_root:
                    continue
                os.makedirs(os.path.dirname(target), exist_ok=True)
                f.save(target)
                try:
                    total += os.path.getsize(target)
                except OSError:
                    pass
                written += 1
            self.logger.info(
                f"Ephys upload: {written} file(s), {total} bytes -> {dest_root}"
            )
            if written:
                try:
                    self.facade.mark_ephys_uploaded(session_name)
                except Exception as e:  # noqa: BLE001 -- the upload itself worked
                    self.logger.warning(f"mark_ephys_uploaded({session_name}): {e}")
            return jsonify({"files": written, "bytes": total, "dir": dest_root})

        @self.app.route("/fonts/<font_id>/<filename>")
        def serve_font(font_id, filename):
            """An added font's file (FontStore). No auth: fonts aren't
            sensitive and every viewer, signed in or not, needs them. Names
            are content hashes, so a long immutable cache is safe."""
            path = self.font_store.file_path(font_id, filename)
            if not path:
                return "Not found", 404
            resp = send_file(path, mimetype=FONT_MIME_BY_EXT[filename.rsplit(".", 1)[1]])
            resp.headers["Cache-Control"] = "public, max-age=31536000, immutable"
            return resp

        @self.app.route("/api/fonts", methods=["POST"])
        def upload_font():
            """Multipart upload of one font from the Frontend settings tab: a
            `meta` JSON field (see FontStore.save) plus one file field per
            face. The browser fetched the files (from Google Fonts, or files
            dropped on the page), so the controller needs no internet. Same
            short-lived token auth as the session downloads."""
            if not self._check_download_token(request.args.get("token")):
                return jsonify({"error": "Login required to add fonts"}), 401
            if (request.content_length or 0) > FONT_MAX_UPLOAD_BYTES:
                return jsonify({"error": "Font upload is too large"}), 413
            try:
                meta = json.loads(request.form.get("meta") or "{}")
                files = {key: f.read(FONT_MAX_UPLOAD_BYTES + 1)
                         for key, f in request.files.items()}
                saved = self.font_store.save(meta, files)
            except ValueError as e:   # FontError, or malformed meta JSON
                return jsonify({"error": str(e)}), 400
            self.socketio.emit("controller_config_response",
                               {"config": self._controller_config_payload()})
            return jsonify({"font": saved})

        @self.app.route("/api/ptp_history.csv")
        def download_ptp_history():
            if not self._check_download_token(request.args.get("token")):
                return "Unauthorized -- request a download token first", 401
            # ?hours=N restricts to the last N hours (default 24, matching
            # export_ptp_history_csv's own default); ?hours=all requests
            # the entire retained buffer instead.
            hours_param = request.args.get("hours")
            if hours_param is None:
                hours, filename_part = 24.0, "24h"
            elif hours_param.lower() == "all":
                hours, filename_part = None, "all"
            else:
                try:
                    hours = float(hours_param)
                except ValueError:
                    return "Invalid hours parameter", 400
                if hours <= 0:
                    return "hours must be positive, or 'all'", 400
                filename_part = f"{hours_param}h"
            # export_ptp_history_csv() is a generator (one CSV row per
            # yield) -- Response streams it directly rather than buffering
            # the whole export in memory first, same reasoning as
            # _stream_zip_response above for session downloads.
            return Response(
                self.facade.export_ptp_history_csv(hours),
                mimetype="text/csv",
                headers={
                    "Content-Disposition":
                        f"attachment; filename=ptp_history_{filename_part}.csv"
                },
            )

        @self.app.route("/api/nas_history.csv")
        def download_nas_history():
            if not self._check_download_token(request.args.get("token")):
                return "Unauthorized -- request a download token first", 401
            hours_param = request.args.get("hours")
            if hours_param is None or hours_param.lower() == "all":
                hours, filename_part = None, "all"
            else:
                try:
                    hours = float(hours_param)
                except ValueError:
                    return "Invalid hours parameter", 400
                if hours <= 0:
                    return "hours must be positive, or 'all'", 400
                filename_part = f"{hours_param}h"
            return Response(
                self._nas_history_csv(hours),
                mimetype="text/csv",
                headers={
                    "Content-Disposition":
                        f"attachment; filename=nas_history_{filename_part}.csv"
                },
            )

        @self.app.route("/api/data_rate_history.csv")
        def download_data_rate_history():
            if not self._check_download_token(request.args.get("token")):
                return "Unauthorized -- request a download token first", 401
            hours_param = request.args.get("hours")
            if hours_param is None or hours_param.lower() == "all":
                hours, filename_part = None, "all"
            else:
                try:
                    hours = float(hours_param)
                except ValueError:
                    return "Invalid hours parameter", 400
                if hours <= 0:
                    return "hours must be positive, or 'all'", 400
                filename_part = f"{hours_param}h"
            return Response(
                self._data_rate_history_csv(hours),
                mimetype="text/csv",
                headers={
                    "Content-Disposition":
                        f"attachment; filename=data_rate_history_{filename_part}.csv"
                },
            )

        @self.socketio.on("create_session")
        def handle_create_session(data):
            if not self._require_auth("session_error", {"error": "Login required for this action"}):
                return
            target = data.get("target")
            session_name = data.get("session_name")
            duration_minutes = data.get("duration_minutes")  # None = infinite
            researcher = data.get("researcher") or None
            unattended = bool(data.get("unattended"))
            protocol_name = data.get("protocol") or None
            self.logger.info(
                f"Received request to create session {session_name} targeting {target} "
                f"(duration_minutes={duration_minutes}, unattended={unattended}, "
                f"protocol={protocol_name})"
            )
            nas_error = self._check_nas_free_space()
            if nas_error:
                self.logger.error(f"NAS pre-check failed: {nas_error}")
                self.socketio.emit("session_error", {"error": f"NAS unreachable — {nas_error}"})
                return
            result = self.facade.create_session(session_name, target, duration_minutes, researcher,
                                                unattended=unattended, protocol_name=protocol_name,
                                                ephys=bool(data.get("ephys")),
                                                external_sync=data.get("external_sync") or None)
            if result and not result.get("success"):
                self.socketio.emit("session_error", {"error": result.get("error")})
            elif result and result.get("success"):
                self._write_session_metadata(result["session_name"], target)
                # Sessions are created PENDING now, not auto-started -- the
                # frontend needs a direct signal (not just waiting on
                # sessions_update to eventually reflect it) to know exactly
                # which session to close the drawer and navigate to.
                self.socketio.emit("create_session_result", {
                    "success": True,
                    "session_name": result["session_name"],
                })


        @self.socketio.on("update_pending_session")
        def handle_update_pending_session(data):
            if not self._require_auth("session_error", {"error": "Login required for this action"}):
                return
            session_name = data.get("session_name")
            new_session_name = data.get("new_session_name")
            duration_minutes = data.get("duration_minutes")
            self.logger.info(f"Received request to update pending session '{session_name}'")
            result = self.facade.update_pending_session(session_name, new_session_name, duration_minutes)
            if result and not result.get("success"):
                self.socketio.emit("session_error", {"error": result.get("error")})
            elif result and result.get("success"):
                # Echoed back even when the name didn't change, so the
                # frontend has one consistent event to listen for -- it
                # only needs to act (navigate) when session_name differs
                # from what it sent.
                self.socketio.emit("update_pending_session_result", {
                    "success": True,
                    "session_name": result["session_name"],
                })


        @self.socketio.on("create_scheduled_session")
        def handle_create_scheduled_session(data):
            if not self._require_auth("session_error", {"error": "Login required for this action"}):
                return
            target = data.get("target")
            session_name = data.get("session_name")
            start_time = data.get("start_time")
            end_time = data.get("end_time")
            days = data.get("days")  # list of ints (0=Mon…6=Sun), None/[] = every day
            researcher = data.get("researcher") or None
            self.logger.info(f"Received request to create scheduled session {session_name} targeting {target} between {start_time} and {end_time} on days={days}")
            result = self.facade.create_scheduled_session(session_name, target, start_time, end_time, days, researcher,
                                                          protocol_name=data.get("protocol") or None,
                                                          ephys=bool(data.get("ephys")),
                                                          external_sync=data.get("external_sync") or None)
            if result and not result.get("success"):
                self.socketio.emit("session_error", {"error": result.get("error")})
            elif result and result.get("success"):
                self._write_session_metadata(result["session_name"], target)


        @self.socketio.on("force_start_session")
        def handle_force_start_session(data):
            if not self._require_auth("session_error", {"error": "Login required for this action"}):
                return
            session_name = data.get("session_name")
            self.logger.info(f"Received force-start request for session '{session_name}'")
            result = self.facade.force_start_session(session_name)
            self.socketio.emit("force_start_result", {
                "session_name": session_name,
                "success": bool(result and result.get("success")),
                "error": result.get("error") if result and not result.get("success") else None,
            })


        # -- Habitat Session (one session, per-plan recording strategy) -------

        @self.socketio.on("estimate_habitat_volume")
        def handle_estimate_habitat_volume(data):
            from flask_socketio import emit as _emit
            plans = (data or {}).get("plans") or []
            expected_minutes = float((data or {}).get("expected_minutes") or 0)
            _emit("habitat_volume_estimate",
                  self.facade.estimate_habitat_volume(plans, expected_minutes))

        @self.socketio.on("create_habitat_session")
        def handle_create_habitat_session(data):
            if not self._require_auth("session_error",
                                      {"error": "Login required for this action"}):
                return
            data = data or {}
            nas_error = self._check_nas_free_space()
            if nas_error:
                self.socketio.emit("session_error",
                                   {"error": f"NAS unreachable — {nas_error}"})
                return
            result = self.facade.create_habitat_session(
                data.get("session_name"), data.get("plans") or [],
                data.get("researcher") or None, data.get("duration_minutes"),
                ephys=bool(data.get("ephys")),
                external_sync=data.get("external_sync") or None,
            )
            if result and not result.get("success"):
                self.socketio.emit("session_error", {"error": result.get("error")})
            elif result and result.get("success"):
                self._write_session_metadata(result["session_name"],
                                             result["session_name"])
                self.socketio.emit("create_session_result", {
                    "success": True, "session_name": result["session_name"],
                })

        @self.socketio.on("pause_session")
        def handle_pause_session(data):
            if not self._require_auth("session_error",
                                      {"error": "Login required for this action"}):
                return
            result = self.facade.pause_session((data or {}).get("session_name"))
            if result and not result.get("success"):
                self.socketio.emit("session_error", {"error": result.get("error")})

        @self.socketio.on("resume_session")
        def handle_resume_session(data):
            if not self._require_auth("session_error",
                                      {"error": "Login required for this action"}):
                return
            result = self.facade.resume_session((data or {}).get("session_name"))
            if result and not result.get("success"):
                self.socketio.emit("session_error", {"error": result.get("error")})

        @self.socketio.on("stop_session")
        def handle_stop_session(data):
            if not self._require_auth("session_error", {"error": "Login required for this action"}):
                return
            session_name = data.get("session_name")
            self.logger.info(f"Received request to stop session {session_name}")
            self.facade.stop_session(session_name)

        @self.socketio.on("delete_session")
        def handle_delete_session(data):
            if not self._require_auth("session_error", {"error": "Login required for this action"}):
                return
            session_name = data.get("session_name")
            delete_files = data.get("delete_files", True)
            force = data.get("force", False)
            self.logger.info(
                f"Received request to delete session '{session_name}' "
                f"(delete_files={delete_files}, force={force})"
            )
            result = self.facade.delete_session(session_name, delete_files, force)
            if "error" in result:
                self.socketio.emit("session_error", result)

        @self.socketio.on("retry_failed_exports")
        def handle_retry_failed_exports(data):
            if not self._require_auth("session_error", {"error": "Login required for this action"}):
                return
            session_name = data.get("session_name")
            self.logger.info(f"Received request to retry failed exports for session '{session_name}'")
            result = self.facade.retry_failed_exports(session_name)
            if "error" in result:
                self.socketio.emit("session_error", result)

        @self.socketio.on("resolve_pending_exports")
        def handle_resolve_pending_exports(data):
            if not self._require_auth("session_error", {"error": "Login required for this action"}):
                return
            session_name = (data or {}).get("session_name")
            self.logger.info(f"Received request to resolve pending exports for session '{session_name}'")
            result = self.facade.resolve_pending_exports(session_name)
            if "error" in result:
                self.socketio.emit("session_error", result)
            else:
                self.socketio.emit("storage_overview", self._storage_overview())

        @self.socketio.on("clear_fault")
        def handle_clear_fault(data):
            if not self._require_auth("session_error", {"error": "Login required for this action"}):
                return
            session_name = (data or {}).get("session_name")
            self.logger.info(f"Received request to clear fault for session '{session_name}'")
            result = self.facade.clear_fault(session_name)
            if "error" in result:
                self.socketio.emit("session_error", result)

        @self.socketio.on("set_session_expected_duration")
        def handle_set_session_expected_duration(data):
            if not self._require_auth("session_error",
                                      {"error": "Login required for this action"}):
                return
            data = data or {}
            session_name = data.get("session_name")
            minutes = data.get("minutes", None)
            self.logger.info(
                f"Set expected duration for session '{session_name}' -> {minutes}"
            )
            result = self.facade.set_session_expected_duration(session_name, minutes)
            if "error" in result:
                self.socketio.emit("session_error", result)

        @self.socketio.on("estimate_session_projection")
        def handle_estimate_session_projection(data):
            from flask_socketio import emit as _emit
            data = data or {}
            session_name = data.get("session_name")
            horizon = data.get("horizon_minutes", None)
            _emit("session_projection_estimate",
                  self.facade.estimate_session_projection(session_name, horizon))

        @self.socketio.on("request_recording_state_refresh")
        def handle_request_recording_state_refresh(data):
            if not self._require_auth("session_error", {"error": "Login required for this action"}):
                return
            session_name = (data or {}).get("session_name")
            self.logger.info(f"On-demand recording-state refresh requested for session '{session_name}'")
            result = self.facade.request_recording_state_refresh(session_name)
            if "error" in result:
                self.socketio.emit("session_error", result)

        @self.socketio.on("clear_ended_sessions")
        def handle_clear_ended_sessions(data):
            if not self._require_auth("session_error", {"error": "Login required for this action"}):
                return
            delete_files = data.get("delete_files", False) if data else False
            force = data.get("force", False) if data else False
            self.logger.info(
                f"Received request to clear ended sessions (delete_files={delete_files}, force={force})"
            )
            result = self.facade.clear_ended_sessions(delete_files, force)
            if result.get("skipped"):
                names = ", ".join(result["skipped_sessions"])
                self.socketio.emit("session_error", {
                    "error": (
                        f"Cleared {result['cleared']} session(s). Skipped "
                        f"{result['skipped']} with unresolved or failed exports: {names}. "
                        f"They'll stay listed until exports resolve, or force-clear them."
                    ),
                    "export_warning": True,
                    "skipped_sessions": result["skipped_sessions"],
                })

        @self.socketio.on("delete_sessions")
        def handle_delete_sessions(data):
            """Delete the sessions ticked on the session list. Ones held back
            by unresolved/failed exports come back with the same
            export_warning shape as clear_ended_sessions, so the list offers
            a force follow-up for just those."""
            if not self._require_auth("session_error", {"error": "Login required for this action"}):
                return
            data = data or {}
            names = [n for n in (data.get("names") or []) if isinstance(n, str)]
            if not names:
                return
            force = bool(data.get("force"))
            self.logger.info(f"Received request to delete {len(names)} session(s) (force={force})")
            result = self.facade.delete_sessions(
                names, bool(data.get("delete_files", True)), force)
            if result["skipped_sessions"]:
                skipped = result["skipped_sessions"]
                self.socketio.emit("session_error", {
                    "error": (
                        f"Deleted {len(result['deleted'])} session(s). Skipped "
                        f"{len(skipped)} with unresolved or failed exports: "
                        f"{', '.join(skipped)}."
                    ),
                    "export_warning": True,
                    "skipped_sessions": skipped,
                })
            for err in result["errors"]:
                self.socketio.emit("session_error", {"error": f"{err['name']}: {err['error']}"})

        @self.socketio.on("add_module_to_session")
        def handle_add_module_to_session(data):
            if not self._require_auth("session_error", {"error": "Login required for this action"}):
                return
            session_name = data.get("session_name")
            module_id = data.get("module_id")
            self.logger.info(f"Received request to add module '{module_id}' to session '{session_name}'")
            result = self.facade.add_module_to_session(session_name, module_id)
            if not result.get("success"):
                self.socketio.emit("session_error", {"error": result.get("error")})



        """ Experiment Metadata """
        # Experiment metadata
        @self.socketio.on('update_experiment_metadata')
        def handle_update_experiment_metadata(data):
            """Handle experiment metadata updates from frontend"""
            if not self._require_auth("auth_required"):
                return
            # Update stored metadata
            for key in ('experimenter', 'experiment', 'rat_id', 'strain', 'batch', 'stage', 'trial'):
                if key in data:
                    self.experiment_metadata[key] = data[key]

            # Rebuild experiment name
            self.current_experiment_name = self._generate_experiment_name()

            # Send confirmation back to client
            self.socketio.emit('experiment_metadata_updated', {
                'status': 'success',
                'metadata': self.experiment_metadata,
                'experiment_name': self.current_experiment_name
            })


        @self.socketio.on('get_experiment_metadata')
        def handle_get_experiment_metadata(data=None):
            """Handle request for experiment metadata from frontend"""
            # Send current metadata to client
            self.socketio.emit('experiment_metadata_response', {
                'status': 'success',
                'metadata': self.experiment_metadata,
                'experiment_name': self.current_experiment_name
            })


        """Settings Page"""
        @self.socketio.on("get_module_config")
        def handle_get_module_config(data):
            module_id = data.get("module_id")
            self.facade.get_module_config(module_id)


        @self.socketio.on('get_module_configs')
        def handle_get_module_configs(data=None):
            """Handle request for module configuration data"""
            self.logger.info("Get module configs called")
            self.facade.get_module_configs()


        @self.socketio.on('save_module_config')
        def handle_save_module_config(data):
            """Handle save module config from frontend"""
            if not self._require_auth("auth_required"):
                return
            module_id = data['id']
            config = _filter_private_keys(data.get("config", {}))

            if self._config_locked_module_ids([module_id]):
                self.logger.warning(
                    f"Rejected config save for {module_id}: module is recording"
                )
                # To the client that tried to save, not every open browser.
                self.socketio.emit("module_config_error", {
                    "module_id": module_id,
                    "error": (
                        "Cannot change settings while this module is recording — "
                        "stop the session first."
                    ),
                }, room=request.sid)
                return

            self.logger.info(
                f"Received request to save config to module {module_id} "
                f"with data {config}"
            )

            # FrameSync role (sync_mode) is not set by the operator: it's derived
            # by facade.reconcile_framesync() from every camera's
            # framesync_enabled flag once this save is confirmed (modules.py
            # calls it from received_module_config()). That is also where a
            # transmitter's fps/sensor_mode_index change reaches its clients:
            # after the transmitter's echo, so the server restarts before them.
            # Record intent on controller before sending - this sets status to PENDING
            # and stores the target so we can verify the round-trip when the module responds
            self.facade.set_target_module_config(module_id, config)
            # Send the config update command to the module
            self.facade.send_command(module_id, "set_config", config)

        @self.socketio.on('reset_module_config')
        def handle_reset_module_config(data):
            """Handle reset-to-defaults request from frontend"""
            if not self._require_auth("auth_required"):
                return
            module_id = data.get('module_id')
            if self._reject_config_change_if_recording([module_id], module_id=module_id):
                return
            self.logger.info(f"Received reset_module_config request for {module_id}")
            self.facade.send_command(module_id, "reset_config", {})


        @self.socketio.on('apply_section_to_cameras')
        def handle_apply_section_to_cameras(data):
            """Apply one config section from a source camera to all camera modules."""
            if not self._require_auth("auth_required"):
                return
            section = data.get("section")
            section_data = data.get("data", {})
            if not section or not isinstance(section_data, dict) or not section_data:
                self.logger.warning(f"apply_section_to_cameras: invalid payload {data}")
                return
            cameras = [mid for mid, m in self.facade.get_modules().items()
                       if "camera" in (m.get("type") or "")]
            if self._reject_config_change_if_recording(cameras):
                return
            self.logger.info(f"Applying section '{section}' to all camera modules")
            self.facade.apply_section_to_cameras(section, section_data)

        @self.socketio.on('apply_section_to_type')
        def handle_apply_section_to_type(data):
            """Apply one config section to all modules of a given type.
            module_type=None targets all modules regardless of type."""
            if not self._require_auth("auth_required"):
                return
            module_type = data.get("module_type")  # None means all modules
            section = data.get("section")
            section_data = data.get("data", {})
            if not section or not isinstance(section_data, dict) or not section_data:
                self.logger.warning(f"apply_section_to_type: invalid payload {data}")
                return
            targets = [mid for mid, m in self.facade.get_modules().items()
                       if module_type is None or module_type in (m.get("type") or "")]
            if self._reject_config_change_if_recording(targets):
                return
            label = module_type if module_type else "all"
            self.logger.info(f"Applying section '{section}' to all {label} modules")
            self.facade.apply_section_to_type(module_type, section, section_data)

        @self.socketio.on('sync_export_credentials')
        def handle_sync_export_credentials(data):
            """Push this controller's Samba credentials to a single module's export config."""
            if not self._require_auth("auth_required"):
                return
            module_id = data.get("module_id")
            if not module_id:
                return
            result = self.facade.sync_export_to_module(module_id)
            self.socketio.emit("export_sync_result", {"module_id": module_id, **result})

        def _sync_export_to_all_modules(creds: dict) -> None:
            """Push export credentials to every connected module and report
            the result. Shared by the manual 'sync_export_to_all' handler
            below and the auto-sync-on-save path in save_controller_config."""
            modules = self.facade.get_modules()
            results = {
                module_id: self.facade.sync_export_with_creds(module_id, creds)
                for module_id in modules
            }
            success_count = sum(1 for r in results.values() if r.get("success"))
            self.socketio.emit("export_sync_all_result", {
                "results": results,
                "success_count": success_count,
                "total": len(results),
            })

        @self.socketio.on('sync_export_to_all')
        def handle_sync_export_to_all(data=None):
            """Push export credentials to every connected module.

            If the frontend sends share_ip/share_path/share_username/share_password
            in the payload, those values are used and also persisted to the controller
            config.  Otherwise falls back to the currently saved controller config.
            """
            if not self._require_auth("auth_required"):
                return
            data = data or {}
            if "share_ip" in data:
                creds = {
                    "share_ip":       data.get("share_ip", ""),
                    "share_path":     data.get("share_path", "controller_share"),
                    "share_username": data.get("share_username", ""),
                    "share_password": data.get("share_password", ""),
                }
                # Persist so future auto-pushes (on module discovery) use the same values
                current = self.facade.get_config()
                current.setdefault("export", {}).update(creds)
                self.facade.set_config(current)
                self.ensure_export_share_mounted()
            else:
                creds = self.facade.get_export_credentials()

            _sync_export_to_all_modules(creds)

        @self.socketio.on('get_controller_samba_info')
        def handle_get_controller_samba_info(data=None):
            """Return this controller's own Samba share info for the 'Controller Share' preset."""
            # Found while adding get_export_destination below: this handler
            # carries a plaintext Samba password in its response and had no
            # _require_auth at all, unlike every sibling handler in this
            # section (see e.g. sync_export_credentials above). Fixed here
            # rather than left for the new handler to copy.
            if not self._require_auth("auth_required"):
                return
            info = self.facade.get_controller_own_share_info()
            self.socketio.emit("controller_samba_info_response", info)

        @self.socketio.on('get_export_queue')
        def handle_get_export_queue(data=None):
            """The export queue snapshot (who's exporting, how far, who's
            waiting); later changes arrive as `export_queue` pushes."""
            from flask_socketio import emit as _emit
            _emit('export_queue', self.facade.get_export_queue())

        @self.socketio.on('get_export_destination')
        def handle_get_export_destination(data=None):
            """Return where module exports are *actually* going right now --
            distinct from get_controller_samba_info above, which always
            reports the controller's own address for the Settings page's
            "Controller Share" preset regardless of whether an external NAS
            override (export.share_ip) is configured. A habitat deployment
            commonly does export to a separate NAS, not the controller
            itself -- session-detail's "here's where your files are" notice
            needs the real answer, not the preset."""
            if not self._require_auth("auth_required"):
                return
            info = self.facade.get_export_credentials()
            self.socketio.emit("export_destination_response", info)

        """Controller System State"""
        @self.socketio.on("get_system_state")
        def handle_get_system_state(data=None):
            """Handle a request for information about controller system state e.g. recording status ."""
            state = self.facade.get_system_state()
            self.socketio.emit("system_state", state)


        """Controller Level Config"""
        @self.socketio.on('get_controller_config')
        def handle_get_controller_config(data=None):
            self.logger.info("Received request for controller config")
            self.socketio.emit("controller_config_response", {
                "config": self._controller_config_payload()
            })

        @self.socketio.on('save_custom_theme')
        def handle_save_custom_theme(data):
            if not self._require_auth("custom_theme_error",
                                      {"error": "Login required for this action"}):
                return
            data = data or {}
            try:
                saved = self.theme_store.save({
                    "name": data.get("name", ""),
                    "id": data.get("id"),
                    "light": data.get("light"),
                    "dark": data.get("dark"),
                    "source": data.get("source"),
                })
            except ThemeError as e:
                self.socketio.emit("custom_theme_error", {"error": str(e)},
                                   room=request.sid)
                return
            self.socketio.emit("custom_theme_saved", {"theme": saved},
                               room=request.sid)
            # Broadcast so every client's picker (and useControllerTheme)
            # sees the new theme immediately.
            self.socketio.emit("controller_config_response",
                               {"config": self._controller_config_payload()})

        @self.socketio.on('delete_custom_font')
        def handle_delete_custom_font(data):
            if not self._require_auth("custom_font_error",
                                      {"error": "Login required for this action"}):
                return
            try:
                self.font_store.delete((data or {}).get("id", ""))
            except FontError as e:
                self.socketio.emit("custom_font_error", {"error": str(e)},
                                   room=request.sid)
                return
            self.socketio.emit("controller_config_response",
                               {"config": self._controller_config_payload()})

        @self.socketio.on('delete_custom_theme')
        def handle_delete_custom_theme(data):
            if not self._require_auth("custom_theme_error",
                                      {"error": "Login required for this action"}):
                return
            try:
                self.theme_store.delete((data or {}).get("id", ""))
            except ThemeError as e:
                self.socketio.emit("custom_theme_error", {"error": str(e)},
                                   room=request.sid)
                return
            self.socketio.emit("controller_config_response",
                               {"config": self._controller_config_payload()})


        """First-run setup"""
        @self.socketio.on('get_first_run_state')
        def handle_get_first_run_state(data=None):
            self.socketio.emit("first_run_state", self._first_run_state(),
                               room=request.sid)

        @self.socketio.on('complete_first_run')
        def handle_complete_first_run(data):
            if not self._require_auth("first_run_error",
                                      {"error": "Login required to complete setup"}):
                return
            data = data or {}
            name = str(data.get("name", "")).strip()
            location = str(data.get("location", "")).strip()
            if not name:
                self.socketio.emit("first_run_error",
                                   {"error": "A controller name is required"},
                                   room=request.sid)
                return
            self.facade.set_config({"controller": {"name": name, "location": location}})
            try:
                os.remove(_FIRST_RUN_SENTINEL)
                self.logger.info("First-run setup completed; sentinel removed")
            except FileNotFoundError:
                pass
            except OSError as e:
                self.logger.warning(f"Could not remove first-run sentinel: {e}")
            # Broadcast so any other open client dismisses its copy of the modal,
            # and refresh the controller-config view for anyone on Settings.
            self.socketio.emit("first_run_state", self._first_run_state())
            self.socketio.emit("controller_config_response",
                               {"config": self._controller_config_payload()})


        @self.socketio.on('save_controller_config')
        def handle_save_controller_config(data):
            if not self._require_auth("auth_required"):
                return
            self.logger.info("Saving controller config")
            # Snapshot the export section before overwriting it, so we can
            # tell below whether this particular save actually changed the
            # share credentials (vs. e.g. an unrelated controller.name edit)
            # -- auto-sync should fire on a real credential change, not on
            # every save regardless of section.
            old_config = self.facade.get_config()
            old_export = old_config.get("export", {})
            old_rfid_db = old_config.get("rfid_db", {})
            new_config = _filter_private_keys(data.get("config", {}))
            # custom_themes / custom_fonts ride in the config payload for the
            # frontend's convenience but live only as on-disk files -- never
            # let a save round-trip them into active_config.json.
            if isinstance(new_config.get("frontend"), dict):
                new_config["frontend"].pop("custom_themes", None)
                new_config["frontend"].pop("custom_fonts", None)
            self.facade.set_config(new_config)
            self.socketio.emit("controller_config_response", {
                "config": self._controller_config_payload()
            })

            new_export = new_config.get("export", {})
            share_keys = ("share_ip", "share_path", "share_username", "share_password")
            export_changed = any(
                old_export.get(k) != new_export.get(k) for k in share_keys
            )
            # The controller is the single authority for the export destination,
            # so a
            # changed share config is always pushed to every connected module
            # here rather than leaving them on stale credentials until they
            # reconnect. The "Sync to All Modules" button remains as a manual
            # re-push. ensure_export_share_mounted() is for the controller's own
            # file browser and is independent of the module push.
            if export_changed:
                self.ensure_export_share_mounted()
                creds = self.facade.get_export_credentials()
                if creds:
                    _sync_export_to_all_modules(creds)

            # Same rule for the RFID database settings: a real change is
            # pushed to every RFID module straight away.
            if "rfid_db" in new_config and new_config["rfid_db"] != old_rfid_db:
                self.socketio.emit("rfid_db_sync_result",
                                   self.facade.push_rfid_db_settings_to_all())

        @self.socketio.on('sync_rfid_db_to_all')
        def handle_sync_rfid_db_to_all(data=None):
            """Re-push the saved rfid_db settings to every RFID module."""
            if not self._require_auth("auth_required"):
                return
            self.socketio.emit("rfid_db_sync_result",
                               self.facade.push_rfid_db_settings_to_all(),
                               room=request.sid)

        @self.socketio.on('test_rfid_db')
        def handle_test_rfid_db(data=None):
            """Ask one RFID module to try its saved database settings; the
            module's answer comes back as rfid_db_test_result."""
            if not self._require_auth("auth_required"):
                return
            module_id = (data or {}).get("module_id", "")
            if not self.facade.test_rfid_db(module_id):
                self.socketio.emit("rfid_db_test_result", {
                    "module_id": module_id, "ok": False,
                    "message": "Not a connected RFID module",
                }, room=request.sid)


        @self.socketio.on("get_controller_info")
        def handle_get_controller_info(data=None):
            import socket as _socket
            version = _read_running_version()
            try:
                nm = subprocess.run(
                    ["nmcli", "-g", "IP4.ADDRESS", "device", "show", "eth0"],
                    capture_output=True, text=True, timeout=5
                )
                ip = nm.stdout.strip().split("/")[0] if nm.returncode == 0 else "unknown"
            except Exception:
                ip = "unknown"
            name = self.config.get("controller.name", _socket.gethostname())
            self.socketio.emit("controller_info_response", {
                "ip": ip, "version": version, "hostname": name,
                "default_admin_password": self._admin_password_is_default(),
            })


        @self.socketio.on("get_controller_health")
        def handle_get_controller_health(data=None):
            import shutil
            health = {}
            # IP — read eth0 directly so wlan0 is never returned
            try:
                nm = subprocess.run(
                    ["nmcli", "-g", "IP4.ADDRESS", "device", "show", "eth0"],
                    capture_output=True, text=True, timeout=5
                )
                health['ip'] = nm.stdout.strip().split("/")[0] if nm.returncode == 0 else None
            except Exception:
                health['ip'] = None
            # CPU temperature
            try:
                with open('/sys/class/thermal/thermal_zone0/temp') as f:
                    health['cpu_temp'] = round(int(f.read().strip()) / 1000, 1)
            except Exception:
                health['cpu_temp'] = None
            # Throttle / under-voltage bitmask (Pi 5 PoE power + thermal). Raw
            # int; decode with src.shared.health.decode_throttled on the UI side.
            try:
                out = subprocess.run(
                    ["vcgencmd", "get_throttled"],
                    capture_output=True, text=True, timeout=5,
                )
                health['throttled'] = (
                    int(out.stdout.strip().split("=", 1)[1], 16)
                    if out.returncode == 0 else None
                )
            except Exception:
                health['throttled'] = None
            # CPU usage — read /proc/stat twice with a short sleep for accuracy
            try:
                def _read_cpu_stat():
                    with open('/proc/stat') as f:
                        fields = f.readline().split()
                    vals = list(map(int, fields[1:]))
                    idle = vals[3]
                    total = sum(vals)
                    return idle, total
                idle1, total1 = _read_cpu_stat()
                import time as _time
                _time.sleep(0.5)
                idle2, total2 = _read_cpu_stat()
                delta_total = total2 - total1
                delta_idle  = idle2  - idle1
                health['cpu_usage'] = round((1 - delta_idle / delta_total) * 100, 1) if delta_total else 0.0
            except Exception:
                health['cpu_usage'] = None
            # Memory
            try:
                import psutil
                mem = psutil.virtual_memory()
                health['memory_usage'] = round(mem.percent, 1)
                health['memory_total_gb'] = round(mem.total / (1024 ** 3), 1)
            except ImportError:
                try:
                    with open('/proc/meminfo') as f:
                        lines = f.readlines()
                    info = {l.split(':')[0]: int(l.split()[1]) for l in lines if ':' in l}
                    total = info.get('MemTotal', 0)
                    available = info.get('MemAvailable', 0)
                    health['memory_usage'] = round((total - available) / total * 100, 1) if total else None
                    health['memory_total_gb'] = round(total / (1024 ** 2), 1) if total else None  # kB → GB
                except Exception:
                    health['memory_usage'] = None
                    health['memory_total_gb'] = None
            # Disk
            try:
                usage = shutil.disk_usage('/var/lib/saviour')
                health['disk_used_pct'] = round(usage.used / usage.total * 100, 1)
                health['disk_free_gb'] = round(usage.free / (1024 ** 3), 1)
                health['disk_used_gb'] = round(usage.used / (1024 ** 3), 1)
                health['disk_total_gb'] = round(usage.total / (1024 ** 3), 1)
            except Exception:
                try:
                    usage = shutil.disk_usage('/')
                    health['disk_used_pct'] = round(usage.used / usage.total * 100, 1)
                    health['disk_free_gb'] = round(usage.free / (1024 ** 3), 1)
                    health['disk_used_gb'] = round(usage.used / (1024 ** 3), 1)
                    health['disk_total_gb'] = round(usage.total / (1024 ** 3), 1)
                except Exception:
                    health['disk_used_pct'] = None
                    health['disk_free_gb'] = None
                    health['disk_used_gb'] = None
                    health['disk_total_gb'] = None
            # Version
            health['version'] = _read_running_version() or None
            # Controller clock (UTC ISO-8601) — lets the frontend detect gross clock drift
            from datetime import datetime
            health['controller_time'] = datetime.now(UTC).isoformat()
            # Controller uptime in seconds
            health['uptime'] = round(self.facade.get_uptime())
            # Supervised long-lived threads (src/shared/supervised.py)
            from src.shared.supervised import REGISTRY
            health['supervised_threads'] = REGISTRY.snapshot()
            # wlan0/WAN firewall actually in effect? (System page warning)
            try:
                from src.controller.firewall_status import firewall_status
                health['firewall'] = firewall_status()
            except Exception:
                health['firewall'] = None
            self.socketio.emit("controller_health_response", health)


        @self.socketio.on("get_health_summary")
        def handle_get_health_summary(data=None):
            summary = self.facade.get_health_summary()
            self.socketio.emit("health_summary_response", summary)

        @self.socketio.on("get_nas_health")
        def handle_get_nas_health(data=None):
            self.socketio.emit("nas_health_update", self._nas_health)

        @self.socketio.on("get_storage_overview")
        def handle_get_storage_overview(data=None):
            self.socketio.emit("storage_overview", self._storage_overview())

        @self.socketio.on("estimate_data_rate")
        def handle_estimate_data_rate(data=None):
            """Pre-flight: what MB/min will a session against `target` generate,
            and how long does the share hold at that rate. Read-only, no auth
            gate (same as get_storage_overview)."""
            target = (data or {}).get("target")
            self.socketio.emit("data_rate_estimate", self._estimate_data_rate(target))

        @self.socketio.on("get_nas_history")
        def handle_get_nas_history(data=None):
            hours = (data or {}).get("hours")
            try:
                hours = float(hours) if hours is not None else None
            except (TypeError, ValueError):
                hours = None
            cutoff = time.time() - hours * 3600 if hours else None
            samples = [
                [t, free, total] for (t, free, total) in list(self._nas_history)
                if cutoff is None or t >= cutoff
            ]
            # Down-sample so a month of 5-min points can't flood the socket.
            if len(samples) > self._NAS_HISTORY_MAX_POINTS:
                step = len(samples) // self._NAS_HISTORY_MAX_POINTS + 1
                samples = samples[::step]
            self.socketio.emit("nas_history", {
                "samples": samples,
                "retention_days": self._NAS_HISTORY_RETENTION_S // 86400,
            })

        @self.socketio.on("get_data_rate_history")
        def handle_get_data_rate_history(data=None):
            hours = (data or {}).get("hours")
            try:
                hours = float(hours) if hours is not None else None
            except (TypeError, ValueError):
                hours = None
            cutoff = time.time() - hours * 3600 if hours else None
            samples = [
                [t, fleet] for (t, fleet, _per) in list(self._data_rate_history)
                if cutoff is None or t >= cutoff
            ]
            if len(samples) > self._DATA_RATE_HISTORY_MAX_POINTS:
                step = len(samples) // self._DATA_RATE_HISTORY_MAX_POINTS + 1
                samples = samples[::step]
            self.socketio.emit("data_rate_history", {
                "samples": samples,
                "retention_days": self._DATA_RATE_HISTORY_RETENTION_S // 86400,
            })


        # ── Update package store ──────────────────────────────────────────────
        # The git/zip/snapshot/build primitives live in system_update.py
        # (shared with POST /api/v1/system/update); these handlers add the
        # Socket.IO progress events around them.
        _UPDATE_STORE = su.UPDATE_STORE
        _UPDATE_ZIP   = su.UPDATE_ZIP
        _UPDATE_META  = su.UPDATE_META
        _SRC_ROOT     = su.SRC_ROOT

        # ── Controller self-update snapshots ──────────────────────────────────
        # Taken automatically right before any code path that overwrites the
        # controller's own _SRC_ROOT (ZIP "Update controller", Git pull), so a
        # bad controller update can be rolled back from the UI instead of over
        # SSH. Modules are not covered here by design — they're recovered by
        # staging the (known-good) running controller code and re-pushing it.
        _CTRL_BACKUP_DIR  = su.CTRL_BACKUP_DIR
        _CTRL_BACKUP_KEEP = su.CTRL_BACKUP_KEEP
        # Excluded from a snapshot: the venv (large; `pip install` re-runs on
        # restart anyway) and git/cache dirs. dist/ is deliberately kept —
        # restoring the built frontend alongside its source makes a revert
        # instant and self-consistent, with no npm build in the loop.
        _CTRL_BACKUP_EXCLUDES = su.CTRL_BACKUP_EXCLUDES

        def _snapshot_controller(reason: str) -> dict:
            """Best-effort snapshot of _SRC_ROOT before an update overwrites
            it (su.snapshot); {"ok": False, ...} on failure."""
            return su.snapshot(reason, _read_running_version() or "unknown",
                               _SRC_ROOT, _CTRL_BACKUP_DIR)

        def _stage_current_version_zip() -> dict:
            """Zip _SRC_ROOT's working tree as the staged update package.
            Shared by "Stage Current" and "Git Pull"."""
            return su.stage_zip(_read_running_version(), _SRC_ROOT,
                                _UPDATE_ZIP, _UPDATE_META)

        def _git_checkout_info() -> dict:
            """Whether _SRC_ROOT is a usable git checkout to pull updates
            from. Most deployed devices only ever receive code via the ZIP
            path, which excludes .git, so their .git (if any) is stale until a
            pull resyncs it."""
            return su.git_checkout_info(_SRC_ROOT)

        @self.app.route("/update/package")
        def serve_update_package():
            if not os.path.exists(_UPDATE_ZIP):
                return "No update staged", 404
            return send_file(_UPDATE_ZIP, as_attachment=True,
                             download_name="saviour-update.zip",
                             mimetype="application/zip")

        @self.app.route("/ssh/<name>")
        def serve_ssh_trust(name):
            """The SSH CA public key, revocation list, login mode and this
            controller's own public key, for modules' `saviour-config
            --apply-ssh` (plans/ssh-certificate-auth.md). Unauthenticated
            like /update/package: all four are public by design (two public
            keys, revoked serials, "keys"/"certs"). 404 on the CA = none
            configured, which makes modules drop their certificate trust and
            login mode."""
            mimetype = self._SSH_TRUST_FILES.get(name)
            path = os.path.join(self._SSH_TRUST_DIR, name)
            if mimetype is None or not os.path.isfile(path):
                return "Not configured", 404
            return send_file(path, mimetype=mimetype, max_age=0)

        def _controller_build_and_restart(rebuild_frontend: bool = True):
            """pip + optional frontend rebuild, then restart saviour.service
            (su.build_and_restart). Run on a worker thread. rebuild_frontend=
            False for the revert path, whose snapshot restored dist/."""
            su.build_and_restart(_SRC_ROOT, rebuild_frontend,
                                 emit=self.socketio.emit)

        def _controller_url() -> str:
            controller_ip = getattr(self.facade, 'get_controller_ip',
                                    lambda: None)() or "localhost"
            try:
                controller_ip = self.facade.controller.network.ip
            except Exception:
                pass
            return f"http://{controller_ip}:5000"

        def _broadcast_update_to_modules() -> int:
            """Tell every connected module to pull + apply the staged package.
            Never touches the controller itself. Returns the module count."""
            controller_url = _controller_url()
            # Every module restarts on an update: never mid-session.
            st = self.facade.get_system_state()
            if st.get("sessions_active") or st.get("recording"):
                self.logger.warning("Module update refused: a session is recording")
                self.socketio.emit("deploy_update_status", {
                    "stage": "modules_refused",
                    "message": "A session is recording, so the modules weren't "
                               "updated (they would restart mid-session). Deploy "
                               "to modules after it stops."})
                return 0
            modules = list(self.facade.get_modules().keys())
            # Every module restarts: don't flag them as missing meanwhile.
            self.facade.restart_rig_grace()
            for mid in modules:
                try:
                    self.facade.send_command(
                        mid, "update_saviour",
                        {"controller_url": controller_url})
                    self.facade.build_sync.sent(mid, time.time())
                except Exception as e:
                    self.logger.error(f"Failed to send update to {mid}: {e}")
            self.socketio.emit(
                "deploy_update_status",
                {"stage": "modules_notified", "count": len(modules)})
            return len(modules)


        @self.socketio.on("get_update_info")
        def handle_get_update_info(data=None):
            from flask_socketio import emit as _emit
            running = _read_running_version()
            staged = None
            if os.path.exists(_UPDATE_META):
                try:
                    with open(_UPDATE_META) as f:
                        staged = json.load(f)
                except Exception:
                    pass
            _emit("update_info", {
                "running_version": running,
                "staged": staged,
                "git": _git_checkout_info(),
                # The browser checks for releases itself (plans/rig-updates.md).
                "release_url": self.config.get("updates.release_url",
                                               DEFAULT_RELEASE_URL),
                "auto_check": bool(self.config.get("updates.auto_check", True)),
            })

        @self.socketio.on("check_git_remote")
        def handle_check_git_remote(data=None):
            """Separate from get_update_info (which several components emit on
            mount) because ls-remote can take seconds offline — only the
            update modal asks, and the answer comes back off a worker thread
            to the requesting client."""
            sid = request.sid

            def _check():
                info = _git_checkout_info()
                result = (su.origin_reachable(_SRC_ROOT) if info.get("available")
                          else {"reachable": False, "reason": info.get("reason")})
                self.socketio.emit("git_remote_status", result, room=sid)

            threading.Thread(target=_check, daemon=True,
                             name="saviour-git-remote-check").start()

        @self.socketio.on("upload_update_start")
        def handle_upload_update_start(data):
            from flask_socketio import emit as _emit
            if not self._require_auth("auth_required"):
                return
            with self._upload_lock:
                self._upload_chunks = {}
                self._upload_meta = {
                    "filename":     data.get("filename", "saviour-update.zip"),
                    "total_chunks": int(data.get("total_chunks", 0)),
                    "total_bytes":  int(data.get("total_bytes", 0)),
                    # A release downloaded by the browser from the release
                    # site (plans/rig-updates.md): staged only if it is
                    # exactly what was published.
                    "expected_sha256": str(data.get("expected_sha256") or ""),
                    "tag":             str(data.get("tag") or ""),
                }
            _emit("upload_update_ack", {"status": "ready"})

        @self.socketio.on("upload_update_chunk")
        def handle_upload_update_chunk(data):
            import io
            import re
            import zipfile

            from flask_socketio import emit as _emit
            if not self._require_auth("auth_required"):
                return
            chunk_index = data.get("index")
            chunk_data  = data.get("data")   # bytes from Socket.IO binary frame
            if chunk_data is None or chunk_index is None:
                return
            with self._upload_lock:
                self._upload_chunks[chunk_index] = (
                    chunk_data if isinstance(chunk_data, (bytes, bytearray))
                    else bytes(chunk_data)
                )
                received = len(self._upload_chunks)
                total    = self._upload_meta.get("total_chunks", 0)
                filename = self._upload_meta.get("filename", "")
                expected_sha = self._upload_meta.get("expected_sha256", "")
                release_tag  = self._upload_meta.get("tag", "")
            _emit("upload_update_progress", {"received": received, "total": total})
            if received < total:
                return
            # All chunks received — assemble and validate
            try:
                assembled = b"".join(
                    self._upload_chunks[i] for i in range(total)
                )
                if not zipfile.is_zipfile(io.BytesIO(assembled)):
                    _emit("upload_update_error", {"error": "File is not a valid ZIP archive"})
                    return
                if expected_sha or release_tag:
                    problem = su.check_release_package(assembled, expected_sha,
                                                       release_tag)
                    if problem:
                        self.logger.warning(f"Release package refused: {problem}")
                        _emit("upload_update_error", {"error": problem})
                        return
                # Try version sources in order of reliability:
                # 1. the version in the filename (saviour-v0.13.zip, or
                #    GitHub's saviour-0.13.zip for tag v0.13)
                # 2. src/__version__.py inside the ZIP (tracked file, updated at tag time)
                # 3. Filename stem as a last resort
                named = su.version_from_filename(filename)
                if release_tag:
                    version = release_tag
                elif named:
                    version = named
                else:
                    version = None
                    try:
                        with zipfile.ZipFile(io.BytesIO(assembled)) as z:
                            for name in z.namelist():
                                if name.split('/')[-1] == '__version__.py':
                                    src = z.read(name).decode()
                                    vm = re.search(r'__version__\s*=\s*["\']([^"\']+)["\']', src)
                                    if vm:
                                        version = vm.group(1)
                                        break
                    except Exception:
                        pass
                    if not version:
                        version = os.path.splitext(filename)[0]
                os.makedirs(_UPDATE_STORE, exist_ok=True)
                tmp = _UPDATE_ZIP + ".tmp"
                with open(tmp, "wb") as f:
                    f.write(assembled)
                os.replace(tmp, _UPDATE_ZIP)
                meta = {
                    "version":     version,
                    "filename":    filename,
                    "size_bytes":  len(assembled),
                    "uploaded_at": timestamps.iso(),
                }
                meta["source"] = "upload"
                if release_tag:
                    meta.update(source="release-site", sha256=expected_sha.lower())
                with open(_UPDATE_META, "w") as f:
                    json.dump(meta, f, indent=2)
                self.logger.info(
                    f"Update package staged: {filename} ({version}, "
                    f"{len(assembled) // 1024} KiB)"
                )
                _emit("upload_update_complete", meta)
            except Exception as e:
                self.logger.error(f"Upload assembly failed: {e}")
                _emit("upload_update_error", {"error": str(e)})

        # ── HEF model upload (apa_camera tracking, hailo_camera AI tab) ───────
        # Browser -> controller (authenticated chunked upload, like the update
        # package) -> staged in _HEF_UPLOAD_DIR and served at
        # /hailo_models/<name> -> the module's fetch_hef command downloads it.
        _HEF_UPLOAD_DIR = "/var/lib/saviour/hailo_uploads"
        _HEF_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,120}\.hef$")
        _HEF_MAX_BYTES = 256 * 1024 * 1024

        @self.app.route("/hailo_models/<name>")
        def serve_hailo_model(name):
            """Unauthenticated like /update/package: modules fetch from here
            on the closed LAN (see the threat model in CLAUDE.md)."""
            path = os.path.join(_HEF_UPLOAD_DIR, name)
            if not _HEF_NAME_RE.match(name) or not os.path.isfile(path):
                return "Not found", 404
            return send_file(path, as_attachment=True, download_name=name,
                             mimetype="application/octet-stream")

        @self.socketio.on("upload_hef_start")
        def handle_upload_hef_start(data):
            from flask_socketio import emit as _emit
            if not self._require_auth("auth_required"):
                return
            data = data or {}
            module_id = data.get("module_id")
            filename = os.path.basename(str(data.get("filename", "")))
            total_bytes = int(data.get("total_bytes", 0))
            if module_id not in self.facade.get_modules():
                _emit("hef_upload_error", {"module_id": module_id, "error": "Unknown module"})
                return
            if not _HEF_NAME_RE.match(filename):
                _emit("hef_upload_error", {"module_id": module_id, "error":
                      "Filename must end in .hef and use only letters, digits, . _ -"})
                return
            if total_bytes <= 0 or total_bytes > _HEF_MAX_BYTES:
                _emit("hef_upload_error", {"module_id": module_id,
                      "error": "HEF must be between 1 byte and 256 MB"})
                return
            with self._upload_lock:
                self._hef_upload = {
                    "module_id": module_id, "filename": filename,
                    "total_chunks": int(data.get("total_chunks", 0)),
                    "total_bytes": total_bytes, "chunks": {},
                }

        @self.socketio.on("upload_hef_chunk")
        def handle_upload_hef_chunk(data):
            from flask_socketio import emit as _emit
            if not self._require_auth("auth_required"):
                return
            index, chunk = (data or {}).get("index"), (data or {}).get("data")
            if index is None or chunk is None:
                return
            with self._upload_lock:
                up = self._hef_upload
                if not up:
                    return
                up["chunks"][index] = bytes(chunk)
                received, total = len(up["chunks"]), up["total_chunks"]
                module_id, filename = up["module_id"], up["filename"]
            _emit("hef_upload_progress", {"module_id": module_id,
                                          "received": received, "total": total})
            if received < total:
                return
            with self._upload_lock:
                assembled = b"".join(up["chunks"][i] for i in range(total))
                self._hef_upload = {}
            try:
                if len(assembled) != up["total_bytes"]:
                    raise ValueError("Upload incomplete: size mismatch")
                os.makedirs(_HEF_UPLOAD_DIR, exist_ok=True)
                dest = os.path.join(_HEF_UPLOAD_DIR, filename)
                with open(dest + ".tmp", "wb") as f:
                    f.write(assembled)
                os.replace(dest + ".tmp", dest)
                controller_ip = "localhost"
                with contextlib.suppress(Exception):
                    controller_ip = self.facade.controller.network.ip
                self.facade.send_command(module_id, "fetch_hef", {
                    "controller_url": f"http://{controller_ip}:5000",
                    "filename": filename,
                })
                self.logger.info(f"HEF {filename} staged for {module_id} "
                                 f"({len(assembled) // 1024} KiB)")
                _emit("hef_upload_complete", {"module_id": module_id, "filename": filename})
            except Exception as e:
                self.logger.error(f"HEF upload failed: {e}")
                _emit("hef_upload_error", {"module_id": module_id, "error": str(e)})

        @self.socketio.on("deploy_update")
        def handle_deploy_update(data=None):
            from flask_socketio import emit as _emit
            if not self._require_auth("auth_required"):
                return
            if not os.path.exists(_UPDATE_ZIP):
                _emit("deploy_update_error",
                     {"error": "No update staged — upload a package first"})
                return
            # Modules only -- the controller is never swept into this
            # broadcast. Updating the controller itself is a separate,
            # deliberate action (deploy_update_to_controller, below),
            # matching how reboot/shutdown already distinguish "all modules"
            # from the controller's own dedicated actions.
            _broadcast_update_to_modules()

        @self.socketio.on("deploy_update_to_controller")
        def handle_deploy_update_to_controller(data=None):
            import shutil

            from flask_socketio import emit as _emit
            if not self._require_auth("auth_required"):
                return
            if not os.path.exists(_UPDATE_ZIP):
                _emit("deploy_update_error",
                     {"error": "No update staged — upload a package first"})
                return
            # One-button update: the controller and then every module restart
            # (modules follow the controller's build by themselves, see
            # module_build_sync), so never during a session.
            if (data or {}).get("then_modules"):
                st = self.facade.get_system_state()
                if st.get("sessions_active") or st.get("recording"):
                    _emit("deploy_update_error", {
                        "error": "A session is active: stop it before updating "
                                 "(the controller and every module restart)."})
                    return

            def _apply_to_controller():
                try:
                    snap = _snapshot_controller("pre-zip-update")
                    self.socketio.emit("deploy_update_status",
                                       {"stage": "backup", "ok": snap.get("ok", False),
                                        "name": snap.get("name")})
                    extract_dir = "/tmp/saviour_update"
                    shutil.rmtree(extract_dir, ignore_errors=True)
                    os.makedirs(extract_dir)
                    extract_preserving_permissions(_UPDATE_ZIP, extract_dir)
                    contents = os.listdir(extract_dir)
                    source = extract_dir
                    if (len(contents) == 1
                            and os.path.isdir(os.path.join(extract_dir, contents[0]))):
                        source = os.path.join(extract_dir, contents[0])
                    subprocess.run([
                        "rsync", "-a",
                        "--chown=pi:pi",
                        "--exclude=env/",
                        "--exclude=.git/",
                        f"{source}/",
                        "/usr/local/src/saviour/",
                    ], check=True)
                except Exception as e:
                    self.logger.error(f"Controller update failed: {e}")
                    self.socketio.emit("deploy_update_error", {"error": str(e)})
                    return
                # pip + frontend rebuild + restart (shared with the git path).
                _controller_build_and_restart()

            threading.Thread(target=_apply_to_controller, daemon=True,
                             name="saviour-deploy-controller").start()

        @self.socketio.on("get_controller_backups")
        def handle_get_controller_backups(data=None):
            """List the pre-update controller snapshots available to revert
            to. Ungated, matching get_update_info — names/versions/timestamps
            only, no payload."""
            from flask_socketio import emit as _emit
            _emit("controller_backups", {
                "backups": _list_dir_backups(_CTRL_BACKUP_DIR),
                "running_version": _read_running_version(),
            })

        @self.socketio.on("revert_controller_update")
        def handle_revert_controller_update(data=None):
            """Restore a controller snapshot (default: the most recent) over
            _SRC_ROOT, regenerate the systemd unit in case the bad update
            drifted it, then restart. dist/ is part of the snapshot so no
            frontend rebuild is needed."""
            from flask_socketio import emit as _emit
            if not self._require_auth("auth_required"):
                return
            backups = _list_dir_backups(_CTRL_BACKUP_DIR)
            if not backups:
                _emit("deploy_update_error",
                      {"error": "No controller backup available to revert to"})
                return
            name = (data or {}).get("name") or backups[0]["name"]
            target = next((b for b in backups if b["name"] == name), None)
            if target is None:
                _emit("deploy_update_error", {"error": f"Backup '{name}' not found"})
                return

            def _do_revert():
                try:
                    src = os.path.join(_CTRL_BACKUP_DIR, name)
                    self.socketio.emit("deploy_update_status",
                                       {"stage": "reverting", "name": name,
                                        "version": target.get("version")})
                    cmd = ["rsync", "-a", "--delete"]
                    cmd += [f"--exclude={e}" for e in _CTRL_BACKUP_EXCLUDES]
                    cmd += [f"{src}/", f"{_SRC_ROOT}/"]
                    subprocess.run(cmd, check=True, capture_output=True,
                                   text=True, timeout=600)
                    # The staged package is the version being left behind.
                    # Drop its record so the restarted controller stages the
                    # reverted code and module version sync takes the modules
                    # back too (else a package from the last hour reads as
                    # "uploaded, waiting to be installed" and sync pauses).
                    try:
                        os.remove(_UPDATE_META)
                    except FileNotFoundError:
                        pass
                except Exception as e:
                    self.logger.error(f"Controller revert failed: {e}")
                    self.socketio.emit("deploy_update_error", {"error": str(e)})
                    return
                # A bad update may have left saviour.service pointing at
                # paths the reverted code doesn't use: put it back, then
                # restart, from outside this service (the regenerate stops
                # it, which used to leave the controller down).
                self.logger.info("Controller reverted: regenerating "
                                 "saviour.service and restarting")
                time.sleep(1)
                su.regenerate_service_and_restart()

            threading.Thread(target=_do_revert, daemon=True,
                             name="saviour-revert-controller").start()

        @self.socketio.on("stage_current_version")
        def handle_stage_current_version(data=None):
            if not self._require_auth("auth_required"):
                return

            def _do_stage():
                try:
                    meta = _stage_current_version_zip()
                    self.socketio.emit("upload_update_complete", meta)
                except Exception as e:
                    self.logger.error(f"Stage current version failed: {e}")
                    self.socketio.emit("upload_update_error", {"error": str(e)})

            threading.Thread(target=_do_stage, daemon=True,
                             name="saviour-stage").start()

        # ── Module version sync (plans/module-version-sync.md) ──────────────
        # The staged package is the rig's build: at startup it is restaged
        # if the controller's own code has changed since, and every 20 s any
        # module on another build that isn't recording gets update_saviour
        # (module_build_sync decides who and when).
        _SYNC_TICK_S = 20
        # An uploaded package waiting to be installed on the controller is
        # left alone this long before startup restages over it.
        _UPLOAD_HOLD_S = 3600

        def _staged_meta() -> dict:
            try:
                with open(_UPDATE_META) as f:
                    return json.load(f)
            except (OSError, ValueError):
                return {}

        def _ensure_reference() -> None:
            from src.shared import build_id as _bid
            own = _bid.compute(_SRC_ROOT)
            meta = _staged_meta()
            if meta.get("build") != own:
                if meta.get("source") in ("upload", "release-site") \
                        and os.path.exists(_UPDATE_ZIP):
                    try:
                        age = time.time() - os.path.getmtime(_UPDATE_ZIP)
                    except OSError:
                        age = _UPLOAD_HOLD_S
                    # Installed already (this start is the restart after
                    # it): nothing to wait for, this build goes to modules.
                    try:
                        installed = _bid.package_installed(_UPDATE_ZIP, _SRC_ROOT)
                    except Exception as e:  # noqa: BLE001 -- can't tell: wait
                        self.logger.warning(f"Couldn't check the staged package: {e}")
                        installed = False
                    if age < _UPLOAD_HOLD_S and not installed:
                        self.logger.info(
                            "Module sync paused: an uploaded package is waiting "
                            "to be installed on the controller")
                        self.facade.build_sync.set_reference(None)
                        return
                    if installed:
                        self.logger.info(
                            f"Uploaded package {meta.get('version')} is installed "
                            f"on this controller")
                self.logger.info(f"Staging this controller's build {own} for modules")
                meta = _stage_current_version_zip()
            self.facade.build_sync.set_reference(meta.get("build"))

        def _build_sync_loop() -> None:
            # The facade is attached after construction (Controller.__init__).
            while getattr(getattr(self, "facade", None), "controller", None) is None:
                time.sleep(2)
            try:
                _ensure_reference()
            except Exception as e:  # noqa: BLE001
                self.logger.error(f"Module sync: couldn't stage this build: {e}")
            meta_mtime = None
            while True:
                time.sleep(_SYNC_TICK_S)
                try:
                    try:
                        mtime = os.path.getmtime(_UPDATE_META)
                    except OSError:
                        mtime = None
                    if mtime != meta_mtime:
                        meta_mtime = mtime
                        meta = _staged_meta()
                        if meta.get("build"):
                            self.facade.build_sync.set_reference(meta["build"])
                        elif meta.get("source") in ("upload", "release-site"):
                            # Waiting to be installed on the controller.
                            self.facade.build_sync.set_reference(None)
                        self.facade.controller.modules.broadcast_updated_modules()
                    if not self.config.get("updates.sync_modules", True):
                        continue
                    due = self.facade.module_build_due()
                    if not due:
                        continue
                    url = _controller_url()
                    for mid in due:
                        self.logger.info(
                            f"Module sync: {mid} is on another build, updating it")
                        params = {"controller_url": url}
                        # force=False (respect update.pinned) only to module
                        # code that knows it: such code reports a build.
                        if self.facade.build_sync.reports_build(mid):
                            params["force"] = False
                        self.facade.send_command(mid, "update_saviour", params)
                        self.facade.build_sync.sent(mid, time.time())
                    self.facade.controller.modules.broadcast_updated_modules()
                except Exception as e:  # noqa: BLE001 -- keep the loop alive
                    self.logger.error(f"Module sync tick failed: {e}")

        if not os.environ.get("PYTEST_CURRENT_TEST"):
            threading.Thread(target=_build_sync_loop, daemon=True,
                             name="saviour-module-build-sync").start()

        @self.socketio.on("stage_and_deploy_modules")
        def handle_stage_and_deploy_modules(data=None):
            """Pain-saver: stage the running code AND push it to every
            module in one action, instead of 'Stage current' then 'Deploy to
            all modules' as two clicks. Controller is untouched."""
            if not self._require_auth("auth_required"):
                return

            def _do():
                try:
                    meta = _stage_current_version_zip()
                    self.socketio.emit("upload_update_complete", meta)
                    _broadcast_update_to_modules()
                except Exception as e:
                    self.logger.error(f"Stage & deploy failed: {e}")
                    self.socketio.emit("upload_update_error", {"error": str(e)})

            threading.Thread(target=_do, daemon=True,
                             name="saviour-stage-deploy").start()

        @self.socketio.on("git_pull_update")
        def handle_git_pull_update(data=None):
            """Fetch + hard-reset the current branch from 'origin', then
            stage the result the same way "Stage Current" does. Deliberately
            only ever pulls from the checkout's own already-configured
            origin/branch -- never a caller-supplied URL or ref -- so this
            doesn't add a new untrusted-input path the way update_saviour's
            caller-supplied controller_url does (see CLAUDE.md's security
            notes on that command).

            A hard reset (not a merge-based pull) is deliberate: a device
            that has ever received a ZIP-based update has a working tree
            that no longer matches what git last checked out (ZIP deploys
            explicitly rsync over .git-tracked files without going through
            git at all), so a merge could spuriously conflict against drift
            git never asked for. Hard reset always lands exactly on
            origin/<branch> regardless of that drift.

            Optional `data`:
              apply_controller: after staging, pip + rebuild frontend +
                                restart this controller onto the new code
                                (replaces the manual npm build / systemctl
                                restart over SSH).
              deploy_modules:   after staging, tell every module to pull the
                                package too. Done before the controller
                                restart so modules can still fetch it.
            """
            if not self._require_auth("auth_required"):
                return
            opts = data or {}
            apply_controller = bool(opts.get("apply_controller"))
            deploy_modules = bool(opts.get("deploy_modules"))
            info = _git_checkout_info()
            if not info.get("available"):
                self.socketio.emit("upload_update_error", {
                    "error": info.get("reason", "Git checkout not available"),
                })
                return
            branch = info["branch"]

            def _do_pull():
                try:
                    self.socketio.emit(
                        "git_pull_status", {"stage": "fetching", "branch": branch},
                    )
                    su.fetch(branch, _SRC_ROOT)
                    # git reset --hard rewrites the controller's live working
                    # tree even for "stage only", so snapshot before it.
                    _snapshot_controller("pre-git-update")
                    self.socketio.emit(
                        "git_pull_status", {"stage": "resetting", "branch": branch},
                    )
                    commit = su.reset_to_origin(branch, _SRC_ROOT)
                    self.logger.info(f"Git pull update: {branch} now at {commit}")
                    self.socketio.emit("git_pull_status", {
                        "stage": "staging", "branch": branch, "commit": commit,
                    })
                    meta = _stage_current_version_zip()
                    self.socketio.emit("upload_update_complete", meta)

                    if deploy_modules:
                        _broadcast_update_to_modules()
                    if apply_controller:
                        self.socketio.emit("git_pull_status", {
                            "stage": "applying", "branch": branch, "commit": commit,
                        })
                        _controller_build_and_restart()  # ends by restarting
                except subprocess.CalledProcessError as e:
                    err = (e.stderr or str(e)).strip()
                    self.logger.error(f"Git pull update failed: {err}")
                    self.socketio.emit(
                        "upload_update_error", {"error": f"git failed: {err}"},
                    )
                except Exception as e:
                    self.logger.error(f"Git pull update failed: {e}")
                    self.socketio.emit("upload_update_error", {"error": str(e)})

            threading.Thread(target=_do_pull, daemon=True,
                             name="saviour-git-pull").start()

        @self.socketio.on("deploy_update_to_module")
        def handle_deploy_update_to_module(data):
            from flask_socketio import emit as _emit
            if not self._require_auth("auth_required"):
                return
            module_id = data.get("module_id") if data else None
            if not module_id:
                _emit("deploy_update_error", {"error": "module_id required"})
                return
            if not os.path.exists(_UPDATE_ZIP):
                _emit("deploy_update_error", {"error": "No update staged — upload a package first"})
                return
            controller_ip = "localhost"
            try:
                controller_ip = self.facade.controller.network.ip
            except Exception:
                pass
            controller_url = f"http://{controller_ip}:5000"
            try:
                self.facade.send_command(module_id, "update_saviour",
                                         {"controller_url": controller_url})
            except Exception as e:
                _emit("deploy_update_error", {"error": str(e)})

        @self.socketio.on('shutdown_saviour')
        def handle_shutdown_saviour(data=None):
            if not self._require_auth("auth_required"):
                return
            self.logger.info("Shutdown SAVIOUR requested — sending shutdown to all modules then shutting down controller")
            modules = self.facade.get_modules() or {}
            for mid in list(modules.keys()):
                try:
                    self.facade.send_command(mid, "shutdown", {})
                except Exception as e:
                    self.logger.error(f"Failed to send shutdown to module {mid}: {e}")
            targets = [{"id": mid, "name": (m or {}).get("name") or mid,
                        "ip": (m or {}).get("ip")}
                       for mid, m in modules.items()]
            self.socketio.emit("shutdown_saviour_ack", {
                "modules": [{"id": t["id"], "name": t["name"], "down": False}
                            for t in targets]})

            def _shutdown():
                # Wait (up to SHUTDOWN_WAIT_S) until every module has
                # actually halted (stops answering ping), reporting each one,
                # so the browser can say when it's safe to cut the power.
                down = shutdown_wait.wait_for_modules_down(
                    targets, timeout_s=shutdown_wait.SHUTDOWN_WAIT_S,
                    on_change=lambda st: self.socketio.emit(
                        "shutdown_saviour_progress", {"modules": st}),
                    sleep=self.socketio.sleep)
                self.socketio.emit("shutdown_saviour_controller", {
                    "all_down": all(down.values()),
                    "halt_s": shutdown_wait.CONTROLLER_HALT_S})
                self.socketio.sleep(1)
                subprocess.Popen(['sudo', 'shutdown', 'now'])
            self.socketio.start_background_task(_shutdown)


        @self.socketio.on('reboot_saviour')
        def handle_reboot_saviour(data=None):
            if not self._require_auth("auth_required"):
                return
            self.logger.info("Reboot SAVIOUR requested — sending reboot to all modules then rebooting controller")
            for mid in list(self.facade.get_modules().keys()):
                try:
                    self.facade.send_command(mid, "reboot", {})
                except Exception as e:
                    self.logger.error(f"Failed to send reboot to module {mid}: {e}")
            self.socketio.emit("reboot_saviour_initiated", {})
            def _reboot():
                time.sleep(3)
                subprocess.Popen(['sudo', 'reboot'])
            threading.Thread(target=_reboot, daemon=True).start()


        @self.socketio.on('restart_saviour_controller_service')
        def handle_restart_controller_service(data=None):
            if not self._require_auth("auth_required"):
                return
            self.logger.info("Controller service restart requested")
            self.socketio.emit("controller_action_ack", {"action": "restart_service"})
            def _restart():
                time.sleep(1)
                subprocess.Popen(['sudo', 'systemctl', 'restart', 'saviour.service'])
            threading.Thread(target=_restart, daemon=True).start()


        @self.socketio.on('run_controller_mend')
        def handle_run_controller_mend(data=None):
            """Run mend.sh on the controller (System page → controller
            Actions → Run mend): packages, venv, frontend rebuild, service
            file, then a service restart. In its own transient systemd unit,
            as modules do (Module.run_mend): as a child of saviour.service
            its restart step would kill mend mid-run. Refused while a
            session is active, since the restart would interrupt it.
            Outcome in /var/log/saviour-mend.log."""
            if not self._require_auth("auth_required"):
                return
            active = self.facade.get_system_state().get("sessions_active", 0)
            if active:
                self.socketio.emit("controller_mend_status", {
                    "ok": False,
                    "message": f"{active} session(s) active: stop them before mending "
                               "(mend restarts the controller)."})
                return
            mend_script = os.path.join(su.SRC_ROOT, "mend.sh")
            argv = ["sudo", "systemd-run", f"--unit={CONTROLLER_MEND_UNIT}", "--collect",
                    "--quiet", "--setenv=HOME=/root", "bash", mend_script]
            self.logger.info(f"Controller mend requested (systemd unit {CONTROLLER_MEND_UNIT})")
            try:
                run = subprocess.run(argv, capture_output=True, text=True,
                                     timeout=30, check=False)
            except (OSError, subprocess.TimeoutExpired) as e:
                run = None
                err = str(e)
            if run is not None and run.returncode == 0:
                self.socketio.emit("controller_mend_status", {
                    "ok": True,
                    "message": "Mend started: the controller rebuilds and restarts in "
                               "a few minutes (log: /var/log/saviour-mend.log)."})
                return
            if run is not None:
                err = (run.stderr or run.stdout or "").strip()
                if "already" in err.lower():
                    err = "mend is already running on the controller"
            self.logger.error(f"Controller mend failed to start: {err}")
            self.socketio.emit("controller_mend_status", {
                "ok": False, "message": f"Could not start mend: {err[-500:]}"})


        @self.socketio.on('reboot_controller')
        def handle_reboot_controller(data=None):
            if not self._require_auth("auth_required"):
                return
            self.logger.info("Controller reboot requested")
            self.socketio.emit("controller_action_ack", {"action": "reboot"})
            def _reboot():
                time.sleep(2)
                subprocess.Popen(['sudo', 'reboot'])
            threading.Thread(target=_reboot, daemon=True).start()


        @self.socketio.on('shutdown_controller')
        def handle_shutdown_controller(data=None):
            if not self._require_auth("auth_required"):
                return
            self.logger.info("Controller shutdown requested")
            self.socketio.emit("controller_action_ack", {"action": "shutdown"})
            def _shutdown():
                time.sleep(2)
                subprocess.Popen(['sudo', 'shutdown', 'now'])
            threading.Thread(target=_shutdown, daemon=True).start()


        @self.socketio.on("test_teams_webhook")
        def handle_test_teams_webhook(data=None):
            if not self._require_auth("auth_required"):
                return
            # Optional: test the URL the operator has typed into the Alerts tab
            # (unsaved) rather than the saved config value.
            override_url = (data or {}).get("webhook_url") if isinstance(data, dict) else None
            def _run():
                success, detail = self.facade.controller.notifier.send_test(webhook_url=override_url)
                self.socketio.emit("teams_test_result", {"success": success, "detail": detail})
            threading.Thread(target=_run, daemon=True, name="teams-test").start()

        @self.socketio.on("test_ntfy")
        def handle_test_ntfy(data=None):
            if not self._require_auth("auth_required"):
                return
            # Like test_teams_webhook: tests the typed (maybe unsaved) URL/token.
            data = data if isinstance(data, dict) else {}
            def _run():
                success, detail = self.facade.controller.notifier.send_ntfy_test(
                    url=data.get("url"), token=data.get("token"))
                self.socketio.emit("ntfy_test_result", {"success": success, "detail": detail})
            threading.Thread(target=_run, daemon=True, name="ntfy-test").start()

        @self.socketio.on("get_bug_report")
        def handle_get_bug_report(data=None):
            if not self._require_auth("auth_required"):
                return
            self.logger.info("Bug report requested")
            # Capture sid here, on the request thread -- it's not available
            # inside the background thread, and the diagnostics zip (raw
            # journalctl output, unredacted config) should only ever reach
            # the socket that asked for it, not every connected guest.
            requester_sid = request.sid
            threading.Thread(
                target=self._collect_bug_report, args=(requester_sid,), daemon=True
            ).start()

        @self.socketio.on("get_session_diagnostics")
        def handle_get_session_diagnostics(data=None):
            if not self._require_auth("auth_required"):
                return
            import re
            session_name = (data or {}).get("session_name", "")
            if not re.fullmatch(r"[A-Za-z0-9_\-]+", session_name):
                from flask_socketio import emit as _emit
                _emit("session_diagnostics_ready", {"error": "invalid session"})
                return
            self.logger.info(f"Session diagnostics requested for {session_name}")
            requester_sid = request.sid
            threading.Thread(
                target=self._collect_session_diagnostics,
                args=(requester_sid, session_name), daemon=True,
            ).start()

        @self.app.route("/api/bug_report/<token>")
        def download_bug_report(token):
            entry = self._bug_report_store.get(token)
            if not entry:
                return "Not found", 404
            data_bytes, filename = entry
            return send_file(
                io.BytesIO(data_bytes),
                mimetype="application/zip",
                as_attachment=True,
                download_name=filename,
            )

        @self.socketio.on("set_controller_time")
        def handle_set_controller_time(data=None):
            from datetime import datetime
            if not self._require_auth("auth_required"):
                return
            self.logger.info("Set controller time requested")
            ntp_was_enabled = False
            try:
                iso = (data or {}).get("iso", "")
                dt = datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(UTC)
                time_str = dt.strftime("%Y-%m-%d %H:%M:%S")

                # timedatectl set-time refuses to run while NTP sync is active.
                # Check current state, disable if needed, and restore afterwards.
                ntp_check = subprocess.run(
                    ["timedatectl", "show", "--property=NTP"],
                    capture_output=True, text=True, timeout=5
                )
                ntp_was_enabled = ntp_check.stdout.strip() == "NTP=yes"
                if ntp_was_enabled:
                    subprocess.run(["timedatectl", "set-ntp", "false"],
                                   capture_output=True, timeout=5)

                result = subprocess.run(
                    ["timedatectl", "set-time", time_str],
                    capture_output=True, text=True, timeout=10
                )
                if result.returncode == 0:
                    self.logger.info(f"Controller time set to {time_str} UTC")
                    self.socketio.emit("set_time_result", {"success": True})
                else:
                    err = result.stderr.strip() or result.stdout.strip() or "timedatectl returned non-zero"
                    self.logger.error(f"timedatectl set-time failed: {err}")
                    self.socketio.emit("set_time_result", {"success": False, "error": err})
            except Exception as e:
                self.logger.error(f"set_controller_time error: {e}")
                self.socketio.emit("set_time_result", {"success": False, "error": str(e)})
            finally:
                if ntp_was_enabled:
                    subprocess.run(["timedatectl", "set-ntp", "true"],
                                   capture_output=True, timeout=5)


        """Viewing exported recordings on the share"""
        @self.socketio.on('get_exported_recordings')
        def handle_get_exported_recordings():
            """Handle request for exported recordings"""
            try:
                recordings = self.get_exported_recordings()
                self.socketio.emit('exported_recordings_list', {
                    'exported_recordings': recordings
                })
            except Exception as e:
                self.logger.error(f"Error getting exported recordings: {e!s}")
                self.socketio.emit('exported_recordings_list', {
                    'exported_recordings': [],
                    'error': str(e)
                })

        @self.socketio.on('get_network_overview')
        def handle_get_network_overview(data=None):
            """System -> Network tab. Read-only; guests may view it, like the
            rest of the System page. Replies to the asking client only."""
            try:
                overview = self.facade.get_network_overview()
            except Exception as e:
                self.logger.exception("get_network_overview failed")
                overview = {"error": str(e)}
            from flask_socketio import emit as _emit
            _emit('network_overview', overview)

        @self.socketio.on('release_dhcp_lease')
        def handle_release_dhcp_lease(data=None):
            """System -> Network tab "Release lease" (admin). Replies to the
            asking client with release_dhcp_lease_result."""
            from flask_socketio import emit as _emit

            from src.controller.network_overview import LeaseReleaseError
            if not self._require_auth('release_dhcp_lease_result',
                                      {"ok": False, "detail": "Login required for this action"}):
                return
            data = data if isinstance(data, dict) else {}
            ip, mac = data.get("ip"), data.get("mac")
            try:
                result = self.facade.release_dhcp_lease(ip, mac)
            except LeaseReleaseError as e:
                result = {"ok": False, "ip": ip, "mac": mac, "detail": str(e)}
            except Exception as e:
                self.logger.exception("release_dhcp_lease failed")
                result = {"ok": False, "ip": ip, "mac": mac, "detail": str(e)}
            _emit('release_dhcp_lease_result', result)

        @self.socketio.on('get_sync_overview')
        def handle_get_sync_overview(data=None):
            """System -> Sync tab. Read-only, so guests may view it like the
            rest of the System page. Replies to the asking client only: the
            payload carries up to 240 history points per module."""
            window_s = (data or {}).get("window_s") if isinstance(data, dict) else None
            try:
                overview = self.facade.get_sync_overview(window_s)
            except Exception as e:
                self.logger.exception("get_sync_overview failed")
                overview = {"error": str(e)}
            from flask_socketio import emit as _emit
            _emit('sync_overview', overview)

        @self.socketio.on('get_module_health')
        def handle_get_module_health():
            """Handle request for module health status"""
            health = self.facade.get_module_health()

            self.socketio.emit('module_health_update', {
                'module_health': health
            })


        """ Recording """
        @self.socketio.on("get_recording_sessions")
        def handle_get_recording_sessions():
            sessions = self.facade.get_recording_sessions()
            serializable = {k: asdict(v) for k, v in sessions.items()}
            self.socketio.emit("recording_sessions", serializable)


        """ Debug """
        @self.socketio.on('get_debug_data')
        def handle_get_debug_info():
            self.logger.info("Received request for debug data")
            debug_data = {}
            debug_data["modules"] = self.facade.get_modules()
            debug_data["module_health"] = self.facade.get_module_health()
            debug_data["module_configs"] = self.facade.get_module_configs()
            self.socketio.emit("debug_data", debug_data)

        """ Login """
        @self.socketio.on("login")
        def handle_login(data):
            password = (data or {}).get("password")
            if self._check_admin_password(password):
                with self._auth_lock:
                    self._authenticated_sids.add(request.sid)
                self.socketio.emit("login_success", room=request.sid)
                self._broadcast_clients()
            else:
                self.socketio.emit("login_error", "Wrong password", room=request.sid)


        @self.socketio.on("logout")
        def handle_logout(data=None):
            # The browser forgets the password itself (auth.js logOut); this
            # drops the live connection's admin rights too, which otherwise
            # lasted until its next reconnect.
            with self._auth_lock:
                self._authenticated_sids.discard(request.sid)
            self.socketio.emit("logout_success", room=request.sid)
            self._broadcast_clients()


        @self.socketio.on("request_download_token")
        def handle_request_download_token(data=None):
            # Session file/zip downloads are plain <a>/window.location GETs
            # with no Socket.IO session of their own, so being in
            # _authenticated_sids doesn't reach them -- this hands the
            # already-authenticated socket a short-lived token to put on
            # the download URL instead. See _issue_download_token.
            if not self._require_auth("auth_required"):
                return
            token = self._issue_download_token()
            self.socketio.emit("download_token", {"token": token}, room=request.sid)


        @self.socketio.on("change_admin_password")
        def handle_change_admin_password(data):
            # Requires the *current* password, not just an existing
            # authenticated connection -- otherwise a session left logged in
            # on a shared screen could silently lock everyone else out.
            if not self._require_auth("change_password_error", {"error": "Login required for this action"}):
                return
            data = data or {}
            current_password = data.get("current_password")
            new_password = data.get("new_password", "")
            if not self._check_admin_password(current_password):
                self.socketio.emit("change_password_error", {"error": "Current password is incorrect"}, room=request.sid)
                return
            if len(new_password) < 8:
                self.socketio.emit("change_password_error", {"error": "New password must be at least 8 characters"}, room=request.sid)
                return
            self._write_admin_password(new_password)
            self.logger.warning(f"Admin password changed at {self._ADMIN_CREDENTIALS_FILE}")
            self.socketio.emit("change_password_success", room=request.sid)


        """ Commands and utility """
        @self.socketio.on('remove_module')
        def handle_remove_module(module):
            if not self._require_auth("auth_required"):
                return
            self.logger.info(f"Received request to remove module: {module['id']}")
            self.facade.remove_module(module['id'])


    def broadcast_module_health(self):
        """Push current module health to all connected frontend clients."""
        self.socketio.emit('module_health_update', {
            'module_health': self.facade.get_module_health()
        })


    def broadcast_recording_state_update(self, module_id: str, status_data: dict):
        """Push a module's latest local recording-pipeline summary (pending/
        to_export/exported) to the frontend as it arrives. See
        Modules.update_recording_state() for why only the folder-summary
        keys are kept, not the raw cmd_ack envelope."""
        summary = {
            k: v for k, v in status_data.items() if k in ("pending", "to_export", "exported")
        }
        self.socketio.emit('module_recording_state_update', {
            'module_id': module_id,
            'summary': summary,
            'last_reported': time.time(),
        })


    def update_modules(self, modules: list):
        """Update the list of modules from the controller service manager"""
        self._modules = modules


    def update_module_readiness(self, module_id: str, ready_status: dict):
        """Update module readiness state and broadcast to all clients"""
        import time

        # Store the readiness status with timestamp
        self.module_readiness[module_id] = {
            'ready': ready_status.get('ready', False),
            'timestamp': time.time(),
            'checks': ready_status.get('checks', {}),
            'error': ready_status.get('error')
        }

        self.logger.info(f"Updated readiness for {module_id}: {'ready' if ready_status.get('ready') else 'not ready'}")

        # Broadcast to all connected clients
        self.socketio.emit('update_module_readiness', {
            'module_id': module_id,
            'ready': ready_status.get('ready', False),
            'timestamp': self.module_readiness[module_id]['timestamp'],
            'checks': ready_status.get('checks', {}),
            'error': ready_status.get('error')
        })


    # ── Bug report ────────────────────────────────────────────────────────────

    def handle_diagnostics_ack(self, module_id: str, data: dict) -> None:
        """Called by controller when a get_diagnostics cmd_ack arrives from a module."""
        with self._diag_lock:
            entry = self._diag_pending.get(module_id)
        if entry:
            entry['data'] = data
            entry['event'].set()

    def _collect_bug_report(self, requester_sid: str) -> None:
        """Background thread: gather logs from controller + all online modules, emit download token.

        Both emits below are scoped to `requester_sid` (the socket that
        asked), not broadcast -- the finished zip carries raw journalctl
        output and sanitised-but-still-sensitive config for every module,
        not something every connected guest should be handed a link to.
        """
        self.socketio.emit(
            "bug_report_status", {"status": "collecting"}, room=requester_sid
        )

        modules = self.facade.get_modules() if self.facade else {}
        online_ids = [mid for mid, m in modules.items() if m.get('online')]

        # Register pending entries before sending commands (avoid race)
        pending = {}
        for mid in online_ids:
            entry = {'event': threading.Event(), 'data': None}
            pending[mid] = entry
        with self._diag_lock:
            self._diag_pending.update(pending)

        # Fire get_diagnostics to every online module
        for mid in online_ids:
            self.facade.send_command(mid, "get_diagnostics", {})

        # Wait up to 15 s for each module
        TIMEOUT = 15
        for mid in online_ids:
            pending[mid]['event'].wait(timeout=TIMEOUT)

        with self._diag_lock:
            for mid in online_ids:
                self._diag_pending.pop(mid, None)

        # Collect controller logs, including the previous boot's service +
        # kernel journal so a controller reboot/hang is diagnosable after the
        # fact (needs persistent journald — setup.sh / mend.sh enable it).
        ctrl_journals = {
            "logs.txt": _journalctl(
                ["-u", "saviour.service", "-n", "5000", "--output=short-precise"]),
            "logs_prevboot.txt": _journalctl(
                ["-u", "saviour.service", "-b", "-1", "-n", "2000",
                 "--output=short-precise"]),
            "kernel.txt": _journalctl(["-k", "-b", "0", "-n", "3000"]),
            "kernel_prevboot.txt": _journalctl(["-k", "-b", "-1", "-n", "3000"]),
            "boots.txt": _journalctl(["--list-boots"]),
        }

        # Build ZIP in memory
        ts = datetime.now(UTC).strftime("%Y%m%d_%H%M%S")
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            for fname, content in ctrl_journals.items():
                zf.writestr(f"saviour_diagnostics_{ts}/controller/{fname}", content)

            ctrl_config = _sanitise_config_dict(self.facade.get_config() if self.facade else {})
            zf.writestr(f"saviour_diagnostics_{ts}/controller/config.json",
                        json.dumps(ctrl_config, indent=2, default=str))

            health = self.facade.get_module_health() if self.facade else {}
            zf.writestr(f"saviour_diagnostics_{ts}/controller/health.json",
                        json.dumps(health, indent=2, default=str))

            # PTP offset history, bounded to the last 24 h so the bundle
            # stays small (the standalone /api/ptp_history.csv route can
            # pull a longer / full-retention window for plotting).
            try:
                ptp_csv = ""
                if self.facade:
                    ptp_csv = "".join(self.facade.export_ptp_history_csv(24.0))
                zf.writestr(
                    f"saviour_diagnostics_{ts}/controller/ptp_history_24h.csv",
                    ptp_csv,
                )
            except Exception as e:
                zf.writestr(
                    f"saviour_diagnostics_{ts}/controller/ptp_history_24h.csv",
                    f"Could not collect PTP history: {e}",
                )

            sessions = self.facade.get_recording_sessions() if self.facade else {}
            zf.writestr(f"saviour_diagnostics_{ts}/controller/sessions.json",
                        json.dumps(sessions, indent=2, default=str))

            offline_ids = [mid for mid, m in modules.items() if not m.get('online')]

            for mid in online_ids:
                data = pending[mid].get('data')
                base = f"saviour_diagnostics_{ts}/modules/{mid}"
                if data:
                    zf.writestr(f"{base}/logs.txt", data.get('logs', '(no logs)'))
                    # Previous-boot service + kernel journal: absent from older
                    # modules, so only write what's actually present.
                    for key, fname in (
                        ("logs_prevboot", "logs_prevboot.txt"),
                        ("kernel_prevboot", "kernel_prevboot.txt"),
                        ("boots", "boots.txt"),
                    ):
                        if data.get(key):
                            zf.writestr(f"{base}/{fname}", data[key])
                    cfg = _sanitise_config_dict(data.get('config', {}))
                    zf.writestr(f"{base}/config.json",
                                json.dumps(cfg, indent=2, default=str))
                else:
                    zf.writestr(f"{base}/logs.txt",
                                "(no response within timeout)")

            manifest = {
                "generated_at": ts,
                "online_modules": online_ids,
                "offline_modules": offline_ids,
                "modules_that_responded": [mid for mid in online_ids if pending[mid].get('data')],
            }
            zf.writestr(f"saviour_diagnostics_{ts}/manifest.json",
                        json.dumps(manifest, indent=2))

        token = secrets.token_urlsafe(16)
        self._bug_report_store = {token: (buf.getvalue(), f"saviour_diagnostics_{ts}.zip")}
        self.socketio.emit(
            "bug_report_ready",
            {"token": token, "filename": f"saviour_diagnostics_{ts}.zip"},
            room=requester_sid,
        )

    def _collect_session_diagnostics(self, requester_sid: str,
                                     session_name: str) -> None:
        """Background thread: everything relevant to one session — the
        controller's journal since it started, that session's own
        modules' current logs, the session_events.log / metadata /
        per-module stop journals already on the share — zipped and handed
        back as a download token (same store/route as the fleet report)."""

        self.socketio.emit("bug_report_status", {"status": "collecting"},
                           room=requester_sid)
        sessions = self.facade.get_recording_sessions() if self.facade else {}
        session = sessions.get(session_name)
        if session is None:
            self.socketio.emit("session_diagnostics_ready",
                               {"error": f"unknown session '{session_name}'"},
                               room=requester_sid)
            return
        sdict = (asdict(session) if hasattr(session, "__dataclass_fields__")
                 else dict(session))
        mods = list(sdict.get("modules", []))

        # journal window: 10 min before the session's start_time (a
        # timestamps.py stamp, UTC), so a module already in a bad state / PTP
        # already drifting before recording began is in the bundle too.
        # journalctl takes the time with an explicit " UTC".
        from datetime import timedelta
        since = None
        start_dt = timestamps.parse(sdict.get("start_time"))
        if start_dt:
            since = (start_dt - timedelta(minutes=10)).strftime("%Y-%m-%d %H:%M:%S") + " UTC"

        modules = self.facade.get_modules() if self.facade else {}
        online = [mid for mid in mods if modules.get(mid, {}).get("online")]

        pending = {mid: {"event": threading.Event(), "data": None}
                   for mid in online}
        with self._diag_lock:
            self._diag_pending.update(pending)
        for mid in online:
            self.facade.send_command(mid, "get_diagnostics", {})
        for mid in online:
            pending[mid]["event"].wait(timeout=15)
        with self._diag_lock:
            for mid in online:
                self._diag_pending.pop(mid, None)

        since_args = (["--since", since] if since else ["-n", "5000"])
        ctrl = {
            "logs_since_session.txt": _journalctl(
                ["-u", "saviour.service", *since_args, "--output=short-precise"]),
            "kernel_since_session.txt": _journalctl(["-k", *since_args]),
        }

        share = os.path.realpath(
            self.config.get("export.mount_path", "/home/pi/controller_share"))
        session_dir = os.path.realpath(os.path.join(share, session_name))
        safe = session_dir.startswith(share + os.sep) and os.path.isdir(session_dir)

        ts = datetime.now(UTC).strftime("%Y%m%d_%H%M%S")
        root = f"session_diagnostics_{session_name}_{ts}"
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr(f"{root}/session.json",
                        json.dumps(sdict, indent=2, default=str))
            for fname, content in ctrl.items():
                zf.writestr(f"{root}/controller/{fname}", content)
            try:
                hours = 24.0
                if since:
                    age = (timestamps.utc_now() - (start_dt - timedelta(minutes=10))
                           ).total_seconds() / 3600
                    hours = max(1.0, min(age + 1, 24 * 30))
                zf.writestr(f"{root}/controller/ptp_history.csv",
                            "".join(self.facade.export_ptp_history_csv(hours)))
            except Exception as e:  # noqa: BLE001
                zf.writestr(f"{root}/controller/ptp_history.csv", f"error: {e}")

            if safe:
                for name in ("session_events.log", "session_metadata.json"):
                    p = os.path.join(session_dir, name)
                    if os.path.isfile(p):
                        with open(p, "rb") as fh:
                            zf.writestr(f"{root}/{name}", fh.read())
                for dp, _dn, fns in os.walk(session_dir):
                    for fn in fns:
                        if "journal" in fn.lower() and fn.lower().endswith(".txt"):
                            fp = os.path.join(dp, fn)
                            rel = os.path.relpath(fp, session_dir).replace(os.sep, "/")
                            with open(fp, "rb") as fh:
                                zf.writestr(
                                    f"{root}/session_journals/{rel}", fh.read()
                                )

            for mid in online:
                data = pending[mid].get("data") or {}
                base = f"{root}/modules/{mid}"
                zf.writestr(f"{base}/logs.txt", data.get("logs", "(no response)"))
                for key, fname in (("logs_prevboot", "logs_prevboot.txt"),
                                   ("kernel_prevboot", "kernel_prevboot.txt"),
                                   ("boots", "boots.txt")):
                    if data.get(key):
                        zf.writestr(f"{base}/{fname}", data[key])
                if data.get("config"):
                    zf.writestr(f"{base}/config.json", json.dumps(
                        _sanitise_config_dict(data["config"]), indent=2, default=str))

            offline = [mid for mid in mods if mid not in online]
            zf.writestr(f"{root}/manifest.json", json.dumps({
                "session_name": session_name,
                "generated_at": ts,
                "session_start": sdict.get("start_time"),
                "since": since,
                "state": sdict.get("state"),
                "online_modules": online,
                "offline_modules": offline,
                "responded": [mid for mid in online if pending[mid].get("data")],
            }, indent=2))

        token = secrets.token_urlsafe(16)
        fn = f"{root}.zip"
        self._bug_report_store = {token: (buf.getvalue(), fn)}
        self.socketio.emit("session_diagnostics_ready",
                           {"token": token, "filename": fn},
                           room=requester_sid)

    def _nas_monitor_loop(self, stop_event: threading.Event | None = None):
        """Supervised (src/shared/supervised.py) NAS health probe loop."""
        stop_event = stop_event or self._nas_monitor_stop
        NAS_CHECK_INTERVAL_S = self.config.get("export.nas_health_interval_s", 300)
        # Brief initial delay so the server is fully up before the first probe.
        stop_event.wait(30)
        while not stop_event.is_set():
            self._run_nas_health_check()
            stop_event.wait(NAS_CHECK_INTERVAL_S)

    def _run_nas_health_check(self):
        now = time.time()
        probe = self._probe_nas()
        error = self._check_nas_free_space(probe)  # applies the min-free threshold

        if not probe["configured"]:
            status = "unconfigured"
        elif not probe["reachable"]:
            status = "error"
        elif error is not None:
            status = "error"
        else:
            status = "ok"

        total = probe["total_bytes"]
        free = probe["free_bytes"]
        free_pct = (free / total * 100) if (total and free is not None) else None
        warn_pct = self.config.get("recording.nas_warn_free_pct", 15)

        new = {
            "status": status,
            "error": error or probe["error"],
            "checked_at": now,
            "destination": self._export_destination_label(),
            "kind": probe.get("kind", "nas"),
            "path": probe.get("path"),
            "reachable": probe["reachable"],
            "writable": probe["writable"],
            "free_bytes": free,
            "total_bytes": total,
            "free_gb": round(free / 1_073_741_824, 1) if free is not None else None,
            "total_gb": round(total / 1_073_741_824, 1) if total else None,
            "used_gb": round((total - free) / 1_073_741_824, 1)
                       if (total and free is not None) else None,
            "free_pct": round(free_pct, 2) if free_pct is not None else None,
            "min_free_pct": self.config.get("recording.nas_min_free_pct", 5),
            "warn_free_pct": warn_pct,
        }
        if new["status"] == "ok" and free_pct is not None and free_pct < warn_pct:
            new["status"] = "warn"

        prev_status = self._nas_health.get("status")
        self._nas_health = new
        if new["status"] != prev_status:
            self.logger.warning(f"NAS health: {prev_status} → {new['status']}"
                                + (f" ({new['error']})" if new.get("error") else ""))

        if free is not None and total:
            self._nas_history.append((now, int(free), int(total)))
            self._prune_nas_history()

        overview = self._storage_overview()
        self._sample_data_rate_history(now, overview)
        self._save_storage_history()

        self.socketio.emit("nas_health_update", new)
        self.socketio.emit("storage_overview", overview)

    def _sample_data_rate_history(self, now: float, overview: dict) -> None:
        """Append one fleet recording-rate point (and per-recording-module
        breakdown) from a storage overview, then prune by age."""
        try:
            dr = overview.get("data_rate") or {}
            fleet = round(dr.get("recording_mb_per_min", 0.0) or 0.0, 1)
            per_module = {
                d["module_id"]: d.get("measured_mb_per_min") or d.get("est_mb_per_min")
                for d in overview.get("disks", [])
                if d.get("recording") and (d.get("measured_mb_per_min")
                                           or d.get("est_mb_per_min"))
            }
            self._data_rate_history.append((now, fleet, per_module))
            cutoff = now - self._DATA_RATE_HISTORY_RETENTION_S
            h = self._data_rate_history
            while h and h[0][0] < cutoff:
                h.popleft()
        except Exception as e:
            self.logger.debug(f"_sample_data_rate_history failed: {e}")

    # Both Storage-page histories, kept across restarts (they were in memory
    # only, so every update or reboot emptied the charts). Written after each
    # sample (default every 5 min); only where the controller state dir exists.
    _STORAGE_HISTORY_FILE = "/var/lib/saviour/controller/storage_history.json"

    def _load_storage_history(self) -> None:
        path = self._STORAGE_HISTORY_FILE
        if not os.path.isfile(path):
            return
        try:
            with open(path) as f:
                data = json.load(f)
            self._nas_history.extend(
                (float(t), int(free), int(total)) for t, free, total in data.get("nas", []))
            self._data_rate_history.extend(
                (float(t), float(fleet), dict(per or {}))
                for t, fleet, per in data.get("rate", []))
            self._prune_nas_history()
        except (OSError, ValueError, TypeError) as e:
            self.logger.warning(f"Storage history unreadable ({e}); starting empty")

    def _save_storage_history(self) -> None:
        path = self._STORAGE_HISTORY_FILE
        if not os.path.isdir(os.path.dirname(path)):
            return
        try:
            tmp = path + ".tmp"
            with open(tmp, "w") as f:
                json.dump({"nas": [list(s) for s in self._nas_history],
                           "rate": [list(s) for s in self._data_rate_history]}, f)
            os.replace(tmp, path)
        except OSError as e:
            self.logger.warning(f"Could not save storage history: {e}")

    def _prune_nas_history(self):
        cutoff = time.time() - self._NAS_HISTORY_RETENTION_S
        h = self._nas_history
        while h and h[0][0] < cutoff:
            h.popleft()

    def _export_destination_label(self) -> str:
        """Human-readable '//ip/share' for the current export target, or a
        fallback when none is configured."""
        ip = self.config.get("export.share_ip", "")
        share = self.config.get("export.share_path", "controller_share")
        if ip:
            return f"//{ip}/{share}"
        return self.config.get("export.mount_path", "/home/pi/controller_share")

    def _storage_overview(self) -> dict:
        """Snapshot for the Storage page: destination/NAS state, aggregate
        export backlog across all sessions, and per-module local disk."""
        # Export backlog
        pending = failed = 0
        exporting_sessions = []
        try:
            sessions = self.facade.get_recording_sessions() if self.facade else {}
        except Exception:
            sessions = {}
        for name, s in sessions.items():
            s_pending = getattr(s, "pending_exports", 0) or 0
            s_failed = getattr(s, "total_exports_failed", 0) or 0
            pending += s_pending
            failed += s_failed
            if s_pending or s_failed:
                exporting_sessions.append({
                    "session_name": name,
                    "state": str(getattr(s, "state", "")),
                    "pending": s_pending,
                    "failed": s_failed,
                    "complete": getattr(s, "total_exports_complete", 0) or 0,
                    "stopped_epoch": getattr(s, "stopped_epoch", None),
                })

        # Per-module local disk + estimated recording data rate
        disks = []
        try:
            health = self.facade.get_module_health() if self.facade else {}
            modules = self.facade.get_modules() if self.facade else {}
        except Exception:
            health, modules = {}, {}
        try:
            configs = self.facade.get_module_configs() if self.facade else {}
            if not isinstance(configs, dict):
                configs = {}
        except Exception:
            configs = {}

        fleet_recording_mb_per_min = 0.0
        recording_module_count = 0
        # Expected fleet-wide rate if every recording-capable module recorded
        # at once -- independent of what's actually recording right now, so
        # the Storage page can show a concrete "the fleet generates ~X MB/min
        # flat out" figure even when idle.
        fleet_est_mb_per_min = 0.0
        fleet_est_module_count = 0
        for mid, h in (health or {}).items():
            used_gb = h.get("disk_used_gb")
            total_gb = h.get("disk_total_gb")
            free_gb = (round(total_gb - used_gb, 1)
                       if (used_gb is not None and total_gb is not None) else None)
            mtype = (modules.get(mid) or {}).get("type")

            cfg = (configs.get(mid) or {}).get("true_config") or {}
            bps, rate_note = estimate_recording_bytes_per_s(mtype, cfg)
            mb_per_min = bytes_per_s_to_mb_per_min(bps)
            # Measured rate (bytes actually hitting disk) when the module is
            # recording -- reality-checks the config estimate.
            measured_mb_per_min = bytes_per_s_to_mb_per_min(h.get("rec_bytes_per_s"))
            # Runway prefers the measured rate when we have one.
            buffer_min = runway_minutes(
                (free_gb * 1024) if free_gb is not None else None,
                measured_mb_per_min or mb_per_min)

            if mb_per_min:
                fleet_est_mb_per_min += mb_per_min
                fleet_est_module_count += 1

            if h.get("recording"):
                rate_for_fleet = measured_mb_per_min or mb_per_min
                if rate_for_fleet:
                    fleet_recording_mb_per_min += rate_for_fleet
                    recording_module_count += 1

            disks.append({
                "module_id": mid,
                "name": (modules.get(mid) or {}).get("name") or mid,
                "type": mtype,
                "used_pct": h.get("disk_space"),
                "free_gb": free_gb,
                "total_gb": total_gb,
                "recording": bool(h.get("recording")),
                "est_mb_per_min": (
                    round(mb_per_min, 1) if mb_per_min is not None else None),
                "measured_mb_per_min": (
                    round(measured_mb_per_min, 1)
                    if measured_mb_per_min is not None else None),
                "est_note": rate_note,
                "local_buffer_min": (
                    round(buffer_min) if buffer_min is not None else None),
            })
        disks.sort(key=lambda d: (d["used_pct"] is None, -(d["used_pct"] or 0)))

        # Share runway at the current combined recording rate (nothing is
        # deleted from the share — it's the archive — so free / rate is the
        # honest "days left" number, complementing the measured trend chart).
        nas = self._nas_health or {}
        share_free_gb = nas.get("free_gb")
        share_runway_hours = None
        if share_free_gb and fleet_recording_mb_per_min > 0:
            share_runway_hours = round(
                share_free_gb * 1024 / fleet_recording_mb_per_min / 60, 1)
        est_share_runway_hours = None
        if share_free_gb and fleet_est_mb_per_min > 0:
            est_share_runway_hours = round(
                share_free_gb * 1024 / fleet_est_mb_per_min / 60, 1)

        try:
            min_free_pct = float(nas.get("min_free_pct")
                                 if nas.get("min_free_pct") is not None
                                 else self.config.get("recording.nas_min_free_pct", 5))
        except (TypeError, ValueError):
            min_free_pct = None
        forecast = fill_forecast(list(self._nas_history), time.time(),
                                 min_free_pct=min_free_pct)

        return {
            "nas": self._nas_health,
            # GB/day the share has filled at over the last 7 days, and when
            # it fills (and crosses the new-session floor) at that rate.
            "fill_forecast": forecast,
            "exports": {
                "pending": pending,
                "failed": failed,
                "sessions": exporting_sessions,
            },
            "disks": disks,
            "data_rate": {
                "recording_mb_per_min": round(fleet_recording_mb_per_min, 2),
                "recording_module_count": recording_module_count,
                "share_runway_hours": share_runway_hours,
                # Expected fleet-wide rate flat out (all recording-capable
                # modules at once), always populated so the page has a
                # concrete number even with nothing recording.
                "fleet_est_mb_per_min": round(fleet_est_mb_per_min, 2),
                "fleet_est_module_count": fleet_est_module_count,
                "est_share_runway_hours": est_share_runway_hours,
            },
        }

    def _estimate_data_rate(self, target: "str | None") -> dict:
        """Per-module + combined recording-rate estimate for `target` (a group
        name, type, or 'all'), using each module's *target* config so it
        answers before a session is created. Falls back to every module when
        target is missing."""
        try:
            if target:
                modules = (self.facade.get_modules_by_target(target)
                           if self.facade else {})
            else:
                modules = self.facade.get_modules() if self.facade else {}
        except Exception:
            modules = {}
        try:
            configs = self.facade.get_module_configs() if self.facade else {}
            if not isinstance(configs, dict):
                configs = {}
        except Exception:
            configs = {}
        try:
            health = self.facade.get_module_health() if self.facade else {}
            if not isinstance(health, dict):
                health = {}
        except Exception:
            health = {}

        per_module = []
        total_mb_per_min = 0.0
        # Shortest time any one target module's local disk lasts at its own
        # rate if export fully stalls -- the first module to fill stops the
        # session, so this caps the "supports this session for X" figure.
        min_local_buffer_min = None
        min_local_buffer_module = None
        for mid, m in (modules or {}).items():
            mtype = (m or {}).get("type")
            cfg = ((configs.get(mid) or {}).get("target_config")
                   or (configs.get(mid) or {}).get("true_config") or {})
            bps, note = estimate_recording_bytes_per_s(mtype, cfg)
            mb_per_min = bytes_per_s_to_mb_per_min(bps)
            if mb_per_min:
                total_mb_per_min += mb_per_min

            h = health.get(mid) or {}
            used_gb, total_gb = h.get("disk_used_gb"), h.get("disk_total_gb")
            free_mb = ((total_gb - used_gb) * 1024
                       if (used_gb is not None and total_gb is not None) else None)
            buf = runway_minutes(free_mb, mb_per_min)
            if buf is not None and (min_local_buffer_min is None
                                    or buf < min_local_buffer_min):
                min_local_buffer_min = buf
                min_local_buffer_module = (m or {}).get("name") or mid

            per_module.append({
                "module_id": mid,
                "name": (m or {}).get("name") or mid,
                "type": mtype,
                "est_mb_per_min": (
                    round(mb_per_min, 1) if mb_per_min is not None else None),
                "est_note": note,
            })

        nas = self._nas_health or {}
        share_free_gb = nas.get("free_gb")
        share_runway_hours = (
            round(share_free_gb * 1024 / total_mb_per_min / 60, 1)
            if share_free_gb and total_mb_per_min > 0 else None
        )
        # share_runway_hours (how long the archive lasts) and
        # min_local_buffer_min (export-outage tolerance) are two different
        # questions and the UI shows them separately. supported_minutes is the
        # conservative "soonest anything could stop this session" combining
        # both -- kept for a future headroom check, not the headline figure.
        supported_minutes = None
        if share_runway_hours is not None:
            supported_minutes = share_runway_hours * 60
        if min_local_buffer_min is not None:
            supported_minutes = (min_local_buffer_min if supported_minutes is None
                                 else min(supported_minutes, min_local_buffer_min))

        return {
            "target": target,
            "modules": per_module,
            "total_mb_per_min": round(total_mb_per_min, 1),
            "total_gb_per_hour": round(total_mb_per_min * 60 / 1024, 2),
            "share_free_gb": share_free_gb,
            "share_runway_hours": share_runway_hours,
            "min_local_buffer_min": (round(min_local_buffer_min)
                                     if min_local_buffer_min is not None else None),
            "min_local_buffer_module": min_local_buffer_module,
            "supported_minutes": (round(supported_minutes)
                                  if supported_minutes is not None else None),
        }

    def _nas_history_csv(self, hours: "float | None" = None):
        """Yield NAS free-space history as CSV text, one row per yield. Mirrors
        Health.export_ptp_history_csv so an operator can plot fill rate over a
        long unattended run."""
        cutoff = time.time() - hours * 3600 if hours is not None else None
        writer = csv.writer(_CsvSink())
        yield writer.writerow(
            ["timestamp_utc", "timestamp_epoch", "free_bytes", "total_bytes", "free_pct"]
        )
        for t, free, total in list(self._nas_history):
            if cutoff is not None and t < cutoff:
                continue
            pct = round(free / total * 100, 3) if total else ""
            ts_utc = datetime.fromtimestamp(t, tz=UTC).isoformat()
            yield writer.writerow([ts_utc, t, free, total, pct])

    def _data_rate_history_csv(self, hours: "float | None" = None):
        """Yield fleet recording-rate history as CSV. Columns: timestamp,
        fleet MB/min, recording-module count, and a per-module JSON blob
        (module set varies over a long run, so it can't be flat columns)."""
        cutoff = time.time() - hours * 3600 if hours is not None else None
        writer = csv.writer(_CsvSink())
        yield writer.writerow(
            ["timestamp_utc", "timestamp_epoch", "fleet_mb_per_min",
             "recording_modules", "per_module_mb_per_min_json"]
        )
        for t, fleet, per in list(self._data_rate_history):
            if cutoff is not None and t < cutoff:
                continue
            ts_utc = datetime.fromtimestamp(t, tz=UTC).isoformat()
            yield writer.writerow(
                [ts_utc, t, fleet, len(per or {}), json.dumps(per or {})])

    def start(self):
        """Start the web interface in a separate thread"""
        if not self._running:
            self.logger.info(f"Starting web interface on port {self.port}")
            self._running = True
            self.web_thread = threading.Thread(
                target=self._run_server,
                daemon=True
            )
            self.web_thread.start()
            self._nas_monitor_stop.clear()
            supervise("nas-monitor", self._nas_monitor_loop,
                      stop_event=self._nas_monitor_stop, logger=self.logger)
            return self.web_thread


    def _run_server(self):
        """Internal method to run the Flask server"""
        self.socketio.run(self.app, host=self.host, port=self.port, debug=False,
                          allow_unsafe_werkzeug=True)


    def stop(self):
        """Stop the web interface"""
        if self._running:
            self._running = False
            self.socketio.stop()


    def list_modules(self):
        """List all discovered modules"""
        self.logger.info("Listing modules")
        modules = self.facade.get_modules()
        return jsonify({"modules": modules})


    def get_exported_recordings(self):
        """Get list of exported recordings from the controller share"""
        recordings = []

        # Get controller share recordings
        if self.habitat_share_dir.exists():
            for file in self.habitat_share_dir.glob('**/*'):
                if file.is_file() and file.suffix in ['.mp4', '.txt']:
                    recordings.append({
                        'filename': f"controller/{file.relative_to(self.habitat_share_dir)!s}",
                        'size': file.stat().st_size,
                        'created': timestamps.iso(timestamps.from_epoch(file.stat().st_ctime)),
                        'is_exported': True,
                        'destination': 'controller'
                    })

        return recordings


    def _get_own_ip(self) -> str:
        """The controller's own eth0 address, read the same synchronous way
        handle_get_controller_info/handle_get_controller_health already do
        -- deliberately not self.network.ip (Network's zeroconf-driven IP
        detection), so this has no dependency on that timing and can be
        called immediately at startup."""
        try:
            result = subprocess.run(
                ["nmcli", "-g", "IP4.ADDRESS", "device", "show", "eth0"],
                capture_output=True, text=True, timeout=5, check=False,
            )
            return result.stdout.strip().split("/")[0] if result.returncode == 0 else ""
        except Exception:
            return ""

    def ensure_export_share_mounted(self) -> bool:
        """Keep export.mount_path in sync with wherever export.share_ip
        currently points, so the session-detail file browser/downloads --
        get_session_file_info/download_session_file/download_session_zip,
        all of which just read export.mount_path as a plain local directory
        -- see the same files modules actually exported, even when that's a
        remote NAS (e.g. habitat's //192.168.1.2/habitat_recording) rather
        than the controller's own share. Call whenever export.* changes
        (see save_controller_config/sync_export_to_all below) and once at
        startup so a reboot doesn't lose the mount.

        No-op (after unmounting any previous NAS mount) when export.share_ip
        is unset or is the controller's own address -- export.mount_path
        should then stay the controller's own local Samba-served directory
        ([controller_share] in smb.conf), not a CIFS mount on top of it;
        mounting a share onto its own backing directory would break the
        controller's own Samba server, not just be redundant.
        """
        default_mount_path = "/home/pi/controller_share"
        mount_point = Path(self.config.get("export.mount_path", default_mount_path))
        nas_ip = self.config.get("export.share_ip", "")
        is_remote = bool(nas_ip) and nas_ip != self._get_own_ip()

        if mount_point.is_mount():
            result = unmount(mount_point)
            if result.returncode != 0:
                self.logger.warning(
                    f"Could not unmount {mount_point} before remount: {result.stderr}"
                )

        if not is_remote:
            return True

        _, share_path, username, password = self._export_share_settings()
        mount_point.mkdir(parents=True, exist_ok=True)
        result = subprocess.run(
            cifs_mount_cmd(nas_ip, share_path, mount_point, username, password,
                           "export-browse"),
            capture_output=True, text=True, check=False,
        )
        if result.returncode != 0:
            self.logger.error(
                f"Failed to mount export share //{nas_ip}/{share_path} "
                f"at {mount_point}: {result.stderr}"
            )
            return False
        self.logger.info(
            f"Mounted export share //{nas_ip}/{share_path} "
            f"at {mount_point} for local browsing"
        )
        return True


    def handle_special_module_status(self, module_id, status):  # noqa: B027
        """To be overriden by rig specific functionality"""
        pass

    def handle_special_command(self, module_id, command, params) -> bool:
        """Rig variants override this to gate a frontend send_command:
        return True if it was handled (and must not be sent on)."""
        return False


    def handle_module_status(self, module_id, status) -> bool:
        """Handle status update from a module and emit to frontend.

        Returns True if this layer (or the variant's
        handle_special_module_status) handled it, so the controller only logs
        a type as unhandled when nothing did."""
        try:
            # Ensure status has required fields
            if not isinstance(status, dict):
                raise ValueError("Status must be a dictionary")

            status_type = status.get('type')
            if not status_type:
                self.logger.warning(f"Bad status type: {status}")

            old_id = self._pending_retypes.pop(module_id, None)
            if old_id:
                self.logger.info(f"{old_id} is back as {module_id}; forgetting {old_id}")
                self.facade.forget_module(old_id)
                self.socketio.emit("module_type_change_result", {
                    "module_id": old_id, "stage": "done", "new_module_id": module_id,
                    "output": f"{old_id} is now {module_id}"})

            for listener in self.module_status_listeners:
                try:
                    listener(module_id, status)
                except Exception as e:
                    self.logger.error(f"Module status listener failed: {e!s}")

            match status_type:
                # Handle recordings list response
                case 'recordings_list':
                    self.logger.debug(f"Broadcasting module recordings for module {module_id}")
                    module_recordings = status.get('recordings', [])

                    # Send individual module recordings response
                    self.socketio.emit('module_recordings', {
                        'module_id': module_id,
                        'recordings': module_recordings
                    })

                # Handle export complete response
                case 'export_complete':
                    self.logger.info(f"Broadcasting export complete for module {module_id}")
                    self.socketio.emit('export_complete', {
                        'module_id': module_id,
                        'success': status.get('success', False),
                        'error': status.get('error'),
                        'filename': status.get('filename')
                    })

                # Handle recording started/stopped status
                case ('recording_started' | 'recording_stopped'):
                    self.logger.info(f"Broadcasting recording status for module {module_id}")
                    self.socketio.emit('module_status', {
                        'module_id': module_id,
                        'status': status
                    })

                # The module itself couldn't start/stop recording (e.g. a racing
                # double-start, or a module-specific stop failure). Must not fall
                # through to handle_special_module_status() (a no-op on most
                # variants): route it into the session-fault path, which drives
                # FaultAlertModal and the Teams alert.
                case ('recording_start_failed' | 'recording_stop_failed'):
                    error = status.get("error", "unknown error")
                    self.logger.warning(f"{status_type} for module {module_id}: {error}")
                    self.facade.report_module_fault(module_id, f"{status_type}: {error}")

                # A module's own self-monitor thread (Recording._monitor_recording_health)
                # reports its capture (e.g. a dead AudioMoth thread, a stalled camera
                # pipeline) looks unhealthy or has recovered. Softer than the fault path
                # above — surfaced as a session warning, not an ERROR.
                case "recording_health_warning":
                    health_status = status.get("status", "unhealthy")
                    message = status.get("message")
                    source = status.get("source", "liveness")
                    self.facade.handle_recording_health_status(
                        module_id, health_status, message, source)

                # A TTL module input-pin edge (ttl_module.py::_send_edge_status),
                # fired live rather than waiting for the session's CSV to export.
                # Fanned out both ways: Socket.IO for the web UI (no listener
                # wired to it yet -- a future task, same as module_config_error)
                # and the /api/v1/events SSE stream, which is the point of this
                # one -- an external experiment controller reacting to a TTL
                # input (lever press, an external trigger) without polling.
                # A bench run of the TTL session protocol (test_protocol):
                # running / finished / stopped / error / refused, for the
                # Protocol tab's Test routine button.
                case "ttl_protocol_test":
                    self.socketio.emit("ttl_protocol_test", {
                        k: v for k, v in status.items() if k != "type"
                    } | {"module_id": module_id})

                # The sound module's half of a rig Test routine.
                case "sound_protocol_test":
                    self.socketio.emit("sound_protocol_test", {
                        k: v for k, v in status.items() if k != "type"
                    } | {"module_id": module_id})

                case "ttl_edge":
                    edge = {
                        "module_id": module_id,
                        "pin": status.get("pin"),
                        "state": status.get("state"),
                        "mode": status.get("mode"),
                        "description": status.get("description"),
                        "timestamp_ns": status.get("timestamp_ns"),
                    }
                    self.socketio.emit("ttl_edge", edge)
                    self._publish_api_event("ttl_edge", edge)

                # RFID reads and presence visits (rfid_module.py), fanned out
                # like ttl_edge: Socket.IO for live monitoring in the web UI
                # and the /api/v1/events SSE stream for an external experiment
                # controller to trigger on. The durable copy is the module's
                # local store + MariaDB sync, not this path (lossy by design).
                case "rfid_read" | "rfid_enter" | "rfid_exit":
                    event = {k: v for k, v in status.items() if k != "type"}
                    event["module_id"] = module_id
                    self.socketio.emit(status_type, event)
                    self._publish_api_event(status_type, event)

                # Per-AudioMoth level/peak/clip from microphone modules at
                # monitoring.levels_hz (habitat dashboard meters). Display
                # only, so Socket.IO and not the SSE stream.
                case "audio_levels":
                    self.socketio.emit("audio_levels", {
                        "module_id": module_id,
                        "levels": status.get("levels") or [],
                        "timestamp": status.get("timestamp"),
                    })

                case "rfid_bus_status":
                    self.socketio.emit("module_status",
                                       {**status, "module_id": module_id})

                # Generic failure path: Command._handle_error() sends this on any
                # unhandled exception (or unknown command) while executing a command.
                # Not a session fault -- "error" covers every command (e.g. a failed
                # trigger_autofocus) -- but it must not vanish: log it and hand it to
                # the frontend.
                case "error":
                    error = status.get("error", "unknown error")
                    self.logger.warning(f"Module {module_id} reported an error: {error}")
                    self.socketio.emit('module_error', {
                        'module_id': module_id,
                        'error': error,
                    })

                # Camera-family status, common to every camera variant (CameraBase
                # itself, not a variant subclass) -- handled here directly rather
                # than delegated to handle_special_module_status, same reasoning as
                # recording_started/stopped above. Without this it fell to
                # case _ -> handle_special_module_status(), which every variant
                # (loom_controller.py etc.) either doesn't override or logs
                # "No logic for ..." and drops -- the crop editor's "Saving..."
                # status would never resolve to saved/failed.
                # crop_editing: the crop editor's full-view mode (set_crop_editing).
                # camera_crop_updated carries the module's whole config for the
                # controller to adopt (controller.py) -- never forward that to
                # browsers: it includes the export share password.
                case "camera_crop_updated" | "crop_editing":
                    self.socketio.emit('module_status', {
                        **{k: v for k, v in status.items() if k != "config"},
                        'module_id': module_id,
                    })

                # loom_camera_module.py's set_loom_roi() sends this on a successful
                # save; LoomRoiLineEditorModal.jsx waits on it to show "Saved".
                case "loom_roi_updated":
                    self.socketio.emit('module_status', {**status, 'module_id': module_id})

                case "lighting_state":
                    # DMX lighting pushes this on every event (phase change,
                    # override, fault, config change).
                    self.socketio.emit("lighting_state", {
                        "module_id": module_id, "state": status.get("state")})

                case "heartbeat":
                    version = status.get("version")
                    if version:
                        self.facade.update_module_version(module_id, version)
                    try:
                        self.facade.observe_module_build(module_id, status)
                    except Exception as e:  # noqa: BLE001 -- never drop the heartbeat ack
                        self.logger.debug(f"build sync observe failed: {e}")
                    self.facade.send_command(module_id, "heartbeat_ack", {})

                case "cmd_ack":
                    command = status.get("command")
                    if command == "get_sensor_modes":
                        self.socketio.emit("sensor_modes_response", {
                            "module_id": module_id,
                            "sensor_modes": status.get("sensor_modes", []),
                            "sensor_model": status.get("sensor_model", ""),
                            "has_autofocus": status.get("has_autofocus", False),
                            "ir_filter_removed": status.get("ir_filter_removed"),
                            "pixel_array": status.get("pixel_array", []),
                        })
                    elif command in self.LIGHTING_COMMANDS:
                        self.socketio.emit("lighting_state", {
                            "module_id": module_id,
                            "command": command,
                            "result": status.get("result"),
                            "error": status.get("error"),
                            "state": status.get("state"),
                        })
                    elif command == "rfid_db_test":
                        self.socketio.emit("rfid_db_test_result", {
                            "module_id": module_id,
                            "ok": bool(status.get("ok")),
                            "message": status.get("message", ""),
                            "status": status.get("status"),
                        })
                    elif command in ("list_hefs", "fetch_hef", "delete_hef", "set_hef_metadata"):
                        self.socketio.emit("hef_list_response", {
                            "module_id": module_id,
                            "hailo_present": status.get("hailo_present", False),
                            "hefs": status.get("hefs", []),
                            "current": status.get("current", ""),
                            "fetched": status.get("fetched"),
                            "metadata_saved": status.get("metadata_saved"),
                            "error": status.get("error"),
                        })
                    elif command == "sync_selftest":
                        # "started", or the module's refusal (recording, no
                        # buzzer pin, ultrasonic tone without the overlay).
                        self.socketio.emit("sync_selftest_state", {
                            "module_id": module_id,
                            "result": status.get("result"),
                            "message": status.get("message", ""),
                        })
                    elif command in ("test_led_strip", "stop_led_test"):
                        # The TTL card's LED strip Test panel.
                        self.socketio.emit("led_test_result", {
                            "module_id": module_id,
                            "command": command,
                            "result": status.get("result"),
                            "message": status.get("message", ""),
                            "strips": status.get("strips"),
                            "seconds": status.get("seconds"),
                        })
                    elif command == "play_sound":
                        # The sound card's output Test buttons.
                        self.socketio.emit("sound_test_result", {
                            "module_id": module_id,
                            "result": status.get("result"),
                            "message": status.get("message", ""),
                        })
                    elif command == "list_audiomoths":
                        self.socketio.emit("audiomoth_list_response", {
                            "module_id": module_id,
                            "audiomoths": status.get("audiomoths", {}),
                            # serial -> {external, active} microphone input
                            "inputs": status.get("inputs", {}),
                        })
                    elif command == "update_saviour":
                        result = status.get("result")
                        if result in ("success", "error"):
                            try:
                                self.facade.build_sync.update_result(
                                    module_id, result == "success",
                                    status.get("output", ""), time.time())
                                self.facade.controller.modules.broadcast_updated_modules()
                            except Exception as e:  # noqa: BLE001
                                self.logger.debug(f"build sync result failed: {e}")
                            self.socketio.emit("module_update_result", {
                                "module_id": module_id,
                                "success": result == "success",
                                "output": status.get("output", ""),
                            })
                        elif result == "progress":
                            # Stage reports for the update modal: downloading
                            # (pct/bytes/total), retrying, unpacking,
                            # installing, sibling (camera 1+ of a dual_camera
                            # Pi, restarted by camera 0's update).
                            self.socketio.emit("module_update_progress", {
                                "module_id": module_id,
                                **{k: status.get(k) for k in (
                                    "stage", "pct", "bytes", "total",
                                    "attempt", "output")},
                            })
                    elif command == "run_mend":
                        result = status.get("result")
                        if result in ("success", "error", "reboot_required"):
                            self.socketio.emit("module_mend_result", {
                                "module_id": module_id,
                                "success": result != "error",
                                "reboot_required": result == "reboot_required",
                                "output": status.get("output", ""),
                            })
                    elif command == "scan_hardware":
                        # "started" is the immediate return; the scan follows.
                        result = status.get("result")
                        if result in ("success", "error"):
                            self.socketio.emit("module_hardware_scan", {
                                "module_id": module_id,
                                "ok": result == "success",
                                "items": status.get("items", []),
                                "suggested": status.get("suggested", []),
                                "current_type": status.get("current_type"),
                                "output": status.get("output", ""),
                            })
                    elif command == "change_module_type":
                        # "started" (preparing), then "success" (reprovisioning
                        # in a detached unit; the module restarts under
                        # new_module_id) or "error" (nothing changed).
                        result = status.get("result")
                        if result == "success" and status.get("new_module_id"):
                            # Forget the old id once the new one reports in
                            # (top of this method), so the old row stays to
                            # show progress until then.
                            self._pending_retypes[status["new_module_id"]] = module_id
                        self.socketio.emit("module_type_change_result", {
                            "module_id": module_id,
                            "stage": result,
                            "output": status.get("output", ""),
                            "new_type": status.get("new_type"),
                            "new_module_id": status.get("new_module_id"),
                        })
                    elif command == "shutdown":
                        self.socketio.emit("module_shutdown_ack", {"module_id": module_id})
                    elif command == "set_loom_roi" and status.get("status") == "error":
                        # set_loom_roi's validation failures (bad polygon/line, or a
                        # write error) come back as the command's own return value,
                        # not a communication.send_status() call, so they surface
                        # here as a cmd_ack rather than through the
                        # loom_roi_updated case above -- translated into the
                        # shape LoomRoiLineEditorModal.jsx listens for.
                        self.socketio.emit('module_status', {
                            'type': 'loom_roi_update_failed',
                            'module_id': module_id,
                            'error': status.get('error', 'unknown error'),
                        })
                    else:
                        self.logger.debug(f"cmd_ack for '{command}' from {module_id} — no web-layer action")

                # Handled in Controller.handle_status_update (export queue,
                # sync self-test, get_status probe replies) or purely
                # informational (MJPEG preview start/stop). Without this they
                # fell to the variant's handle_special_module_status, which
                # logs "No logic for ..." as a WARNING on every module
                # (re)connect and export.
                # The microphone card's Sync tab shows the self-test result
                # (no secrets in it; the Controller also stores it).
                case "sync_selftest_result":
                    self.socketio.emit("sync_selftest_result",
                                       {**status, "module_id": module_id})

                case ("export_ready" | "export_failed" | "export_progress"
                      | "export_integrity_fault"
                      | "status" | "streaming_started"
                      | "streaming_stopped" | "module_config_updated"):
                    # module_config_updated carries the whole config
                    # (share password): adopted in controller.py, never
                    # forwarded to browsers.
                    pass

                case _:
                    return bool(self.handle_special_module_status(module_id, status))
        except Exception as e:
            self.logger.error(f"Error handling module status: {e!s}")
        return True


    def _register_rest_facade_routes(self):
        """
        REST API endpoints - for use by external services e.g. a Matlab script running an experiment that wants to start recordings
        """
        @self.app.route('/facade/list_modules', methods=['GET'])
        def list_modules():
            if not self._check_bearer_auth():
                return jsonify({
                    "error": "Unauthorized -- provide the admin password via "
                             "an 'Authorization: Bearer <password>' header"
                }), 401
            modules = self.facade.get_modules()
            self.logger.debug(f"/facade/list_modules → {len(modules)} modules")
            return jsonify({"modules": modules})


        @self.app.route('/facade/send_command', methods=['POST'])
        def send_command():
            """
            Send a command to a module.  Requires the admin password (the
            same shared credential used to log into the web UI) via an
            Authorization header -- this endpoint can dispatch arbitrary
            commands including shutdown/reboot/start_recording, and unlike
            the Socket.IO handlers it has no browser session to check.

            Request format:
            {
                "command": "string",  # The command to execute
                "module_id": "string", # The module ID or "all"
                "params": {           # Optional parameters
                    "key": "value"
                }
            }

            Example:
            curl -X POST http://192.168.0.98:5000/facade/send_command \\
                -H "Content-Type: application/json" \\
                -H "Authorization: Bearer <admin password>" \\
                -d "{\"command\":\"start_recording\",\"module_id\":\"all\"}"
            """
            if not self._check_bearer_auth():
                return jsonify({
                    "error": "Unauthorized -- provide the admin password via "
                             "an 'Authorization: Bearer <password>' header"
                }), 401

            try:
                if not request.is_json:
                    return jsonify({
                        "error": "Request must be JSON",
                        "content_type": request.content_type,
                        "example": {
                            "command": "start_recording",
                            "module_id": "all"
                        }
                    }), 400

                data = request.get_json(force=True)
                self.logger.info(f"Received command request: {data}")

                command = data.get('command')
                module_id = data.get('module_id')
                params = data.get('params', {})

                if not command or not module_id:
                    return jsonify({
                        "error": "Missing required fields",
                        "required": ["command", "module_id"],
                        "received": {
                            "command": command,
                            "module_id": module_id
                        }
                    }), 400

                self.logger.info(f"Processing command: {command} for module: {module_id}")

                self.facade.send_command(module_id, command, params)
                return jsonify({
                    "status": "success",
                    "message": "Command sent successfully",
                    "command": command,
                    "module_id": module_id
                })

            except Exception as e:
                self.logger.error(f"Error in send_command endpoint: {e!s}")
                return jsonify({
                    "error": str(e),
                    "status": "error"
                }), 500


        @self.app.route('/facade/module_health', methods=['GET'])
        def module_health():
            """Get the health status of all modules"""
            if not self._check_bearer_auth():
                return jsonify({
                    "error": "Unauthorized -- provide the admin password via "
                             "an 'Authorization: Bearer <password>' header"
                }), 401
            health = self.facade.get_module_health()
            self.logger.debug(f"/facade/module_health → {len(health)} modules")
            return jsonify(health)


        @self.app.route('/facade/exported_recordings', methods=['GET'])
        def get_exported_recordings_facade():
            """Get list of exported recordings"""
            if not self._check_bearer_auth():
                return jsonify({
                    "error": "Unauthorized -- provide the admin password via "
                             "an 'Authorization: Bearer <password>' header"
                }), 401
            self.logger.debug("/facade/exported_recordings endpoint called")
            exported_recordings = self.get_exported_recordings()
            return jsonify({"exported_recordings": exported_recordings})
