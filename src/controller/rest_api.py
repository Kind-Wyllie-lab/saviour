#!/usr/bin/env python3
"""
Controller REST API (v1)

A resource-oriented HTTP API for external programs on the lab LAN -- an
experiment controller (pyControl, MATLAB, a bespoke acquisition script)
that needs to read system state or start/stop recordings without driving
the Socket.IO web UI.

Mounted at /api/v1 as a Flask blueprint from web.py. Every route (reads
included) authenticates with a bearer token:

    Authorization: Bearer <secret>

where <secret> is either the shared admin password (the same credential
the web UI login uses -- `sudo cat /etc/saviour/admin_credentials`) or a
named API token minted via POST /api/v1/tokens. A token minted with
{"readonly": true} may call GET routes only (a fat-finger guard for
monitoring scripts). The /api/v1/tokens management routes themselves
require the admin password specifically, so a leaked token cannot mint
more. The controller serves plain HTTP, so the token crosses the LAN in
the clear, exactly as the web UI login already does; the project's
threat model treats the LAN as the trust boundary (see CLAUDE.md
"Project status & threat model"). Do not expose the controller off-LAN.

Both this API and the Socket.IO handlers call the same ControllerFacade
methods -- the REST layer is deliberately thin so the two entry points
cannot drift apart. Session creation additionally reuses web.py's
_check_nas_free_space() preflight and _write_session_metadata().

Response conventions:
  * Success -> the resource as bare JSON (200; 201 for a created session).
  * Failure -> {"error": {"code": <slug>, "message": <text>, ...}} with a
    matching HTTP status:
        400 invalid request      401 bad/missing bearer token
        404 unknown module/session
        409 conflict (module already recording, PTP not synced,
            session not in a state that allows the action)
        503 the export share is configured but unreachable

Scope: read state, a readiness gate, an SSE event stream, the recording
lifecycle for plain sessions, event markers (write + read-back),
per-module config read + partial write, a controller `git pull` self-update
(+ optional fleet module push), an OpenAPI spec, and API-token management.
Arbitrary module commands are intentionally NOT here -- the pre-existing
POST /facade/send_command still covers that escape hatch. Scheduled and
Habitat session *creation*, controller-config writes and per-module
reboot/update are candidates for a later version.
"""

import json
import logging
import os
import queue
import subprocess
import threading
import time
from collections import Counter
from dataclasses import asdict
from functools import wraps

from flask import Blueprint, Response, jsonify, request

from src.shared.cifs import drop_masked_secrets, mask_secret_fields

logger = logging.getLogger(__name__)

API_PREFIX = "/api/v1"

# Longest a PATCH .../config?wait=<secs> will block a worker thread polling
# for the module's set_config ack before returning 202.
_CONFIG_WAIT_MAX_S = 30.0

# Client-side clamp for POST .../pulse duration_ms, matching
# TTLModule._MAX_PULSE_MS (the module clamps its own copy too -- this just
# gives an obviously-wrong caller value a quick rejection without a round
# trip to the module).
_TTL_MAX_PULSE_MS = 2000.0


def _filter_private(d: dict) -> dict:
    """web._filter_private_keys, imported lazily to dodge the web<->rest_api
    import cycle (web.py imports this module at its own import time, before
    _filter_private_keys is defined). Safe at request time."""
    from src.controller.web import _filter_private_keys
    return _filter_private_keys(d)


def _deep_merge(base: dict, patch: dict) -> dict:
    """Recursively merge *patch* onto a copy of *base*. Nested dicts merge
    key-by-key; every other value type (lists included) replaces wholesale
    -- a list can't be meaningfully partial-patched."""
    out = dict(base)
    for k, v in patch.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def _running_version() -> str:
    """Running version string from src/__version__.py (pre-commit-hook
    written, travels inside ZIP deploys). Mirrors notify.py's helper."""
    try:
        from src.__version__ import __version__
        return __version__ or "unknown"
    except Exception:
        return "unknown"


def create_api_blueprint(web) -> Blueprint:
    """Build the /api/v1 blueprint bound to a Web instance.

    A fresh Blueprint per call (so multiple Web instances in a test run
    don't collide). `web` supplies:
      * web.facade                 -- the shared internal API
      * web.config                 -- for the PTP start-gate threshold
      * web._check_bearer_auth()   -- Authorization: Bearer check
      * web._check_nas_free_space()-- export-share preflight
      * web._write_session_metadata()
      * web.get_exported_recordings()
      * web._nas_health            -- last cached share probe (no mount)
    """
    bp = Blueprint("rest_api_v1", __name__, url_prefix=API_PREFIX)

    @bp.after_request
    def _mask_secrets(response):
        """No API response carries a password: module configs (in
        /modules, .../config and its diffs) hold the Samba
        export.share_password, readable even with a readonly token. Masked
        here once for every JSON route; the SSE stream masks per event."""
        if response.is_json and not response.is_streamed:
            data = response.get_json(silent=True)
            if data is not None:
                masked = mask_secret_fields(data)
                if masked != data:
                    response.set_data(json.dumps(masked))
        return response

    # ------------------------------------------------------------------ #
    # helpers
    # ------------------------------------------------------------------ #

    def _error(code: str, message: str, status: int, **extra):
        body = {"code": code, "message": message}
        body.update(extra)
        return jsonify({"error": body}), status

    def require_auth(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            kind = web._bearer_auth_kind()
            if kind is None:
                return _error(
                    "unauthorized",
                    "Provide the admin password or an API token as an "
                    "'Authorization: Bearer <secret>' header",
                    401,
                )
            if kind == "token_readonly" and request.method != "GET":
                return _error(
                    "forbidden", "This API token is read-only", 403)
            return fn(*args, **kwargs)
        return wrapper

    def require_admin(fn):
        """Admin password only -- not an API token. For the token
        management routes."""
        @wraps(fn)
        def wrapper(*args, **kwargs):
            if not web._check_admin_bearer():
                return _error(
                    "unauthorized",
                    "This route requires the admin password (not an API "
                    "token) as an 'Authorization: Bearer <password>' header",
                    401,
                )
            return fn(*args, **kwargs)
        return wrapper

    def _sessions() -> dict:
        return web.facade.get_recording_sessions()

    def _session_dict(name: str) -> dict:
        return asdict(_sessions()[name])

    def _rig() -> dict | None:
        """Expected-vs-present hardware (rig_check.py), or None."""
        try:
            return web.facade.get_rig_check()
        except Exception:
            return None

    def _ptp_gate_ns() -> int:
        return int(web.config.get("recording.ptp_start_gate_us", 50)) * 1000

    def _worst_ptp_ns():
        try:
            return web.facade.get_ptp_sync()
        except Exception:
            return None

    # ------------------------------------------------------------------ #
    # index (unauthenticated -- discloses no state)
    # ------------------------------------------------------------------ #

    @bp.get("/")
    def index():
        return jsonify({
            "name": "SAVIOUR controller REST API",
            "version": "v1",
            "auth": "Authorization: Bearer <admin password or API token>",
            "openapi": f"{API_PREFIX}/openapi.json",
            "docs": "docs/REST_API.md",
            "endpoints": sorted(
                rule.rule for rule in web.app.url_map.iter_rules()
                if rule.rule.startswith(API_PREFIX)
            ),
        })

    @bp.get("/openapi.json")
    def openapi():
        """The hand-maintained OpenAPI 3.1 spec (docs/openapi.yaml),
        rendered to JSON. Open, like the index."""
        spec_path = os.path.join(
            os.path.dirname(__file__), "..", "..", "docs", "openapi.yaml")
        try:
            import yaml
            with open(spec_path) as f:
                return jsonify(yaml.safe_load(f))
        except FileNotFoundError:
            return _error("not_found", "openapi.yaml not found", 404)
        except Exception as exc:  # PyYAML missing / parse error
            return _error(
                "unavailable",
                f"Could not render the spec ({exc}); see docs/openapi.yaml",
                503)

    # ------------------------------------------------------------------ #
    # state / health / ptp
    # ------------------------------------------------------------------ #

    def _ui_clients() -> dict:
        """Web UI browser tabs connected right now (not REST callers)."""
        clients = web._clients_payload()["clients"]
        return {"total": len(clients),
                "admins": sum(1 for c in clients if c["admin"]),
                "ips": sorted({c["ip"] for c in clients})}

    @bp.get("/state")
    @require_auth
    def get_state():
        sessions = _sessions()
        counts = Counter(str(s.state) for s in sessions.values())
        summary = web.facade.get_health_summary()
        worst = _worst_ptp_ns()
        gate_ns = _ptp_gate_ns()
        return jsonify({
            "version": _running_version(),
            "uptime_s": web.facade.get_uptime(),
            "recording": web.facade.get_recording_status(),
            "sessions": {
                "total": len(sessions),
                "active": counts.get("active", 0),
                "pending": counts.get("pending", 0),
                "scheduled": counts.get("scheduled", 0),
                "paused": counts.get("paused", 0),
                "stopped": counts.get("stopped", 0),
                "error": counts.get("error", 0),
            },
            "modules": {
                "total": summary.get("total_modules", 0),
                "online": summary.get("online_modules", 0),
                "offline": summary.get("offline_modules", 0),
                # Not on the controller's build (plans/module-version-sync.md).
                "behind": len(web.facade.modules_on_other_builds()),
            },
            "ptp": {
                "worst_offset_ns": worst,
                "start_gate_ns": gate_ns,
                "synced": worst is not None and worst <= gate_ns,
            },
            "disk": web._nas_health,
            "ui_clients": _ui_clients(),
            "rig": _rig(),
        })

    @bp.get("/readiness")
    @require_auth
    def readiness():
        """One call answering "can I start recording on this target right
        now, and if not, why". Assembled from the same checks
        create_session runs. `?target=` (default "all"). The `share`
        check reads the controller's cached NAS health (no live mount);
        create_session still does an authoritative live probe."""
        target = request.args.get("target", "all")
        modules = web.facade.get_modules_by_target(target)
        mod_ids = list(modules.keys())
        checks: dict = {}

        checks["modules_present"] = {
            "ok": bool(mod_ids),
            "detail": (f"{len(mod_ids)} module(s) match '{target}'" if mod_ids
                       else f"no modules match target '{target}'"),
        }

        offline = sorted(
            m for m, d in modules.items()
            if not (d.get("online") or d.get("status") == "online"))
        checks["modules_online"] = {
            "ok": bool(mod_ids) and not offline,
            "detail": "all online" if not offline
                      else f"offline: {', '.join(offline)}",
        }

        ptp = web.facade.check_ptp_sync(target)
        checks["ptp"] = {
            "ok": bool(ptp.get("ok")),
            "worst_offset_us": ptp.get("max_offset_us"),
            "gate_us": ptp.get(
                "threshold_us",
                web.config.get("recording.ptp_start_gate_us", 50)),
            "detail": ptp.get("error"),
        }

        nas = web._nas_health or {}
        nas_status = nas.get("status", "unknown")
        checks["share"] = {
            "ok": nas_status in ("ok", "warn"),
            "status": nas_status,
            "free_pct": nas.get("free_pct"),
            "detail": nas.get("error") or (
                None if nas_status in ("ok", "warn")
                else "export share health not yet sampled"),
        }

        busy = web._recording_module_ids(mod_ids) if mod_ids else []
        checks["not_already_recording"] = {
            "ok": not busy,
            "detail": "idle" if not busy
                      else f"already recording: {', '.join(sorted(busy))}",
        }

        return jsonify({
            "target": target,
            "ready": all(c["ok"] for c in checks.values()),
            "checks": checks,
            # Advisory only: a short rig never blocks a start (`ready`).
            "rig": _rig(),
        })

    @bp.get("/health")
    @require_auth
    def get_health():
        return jsonify({
            "summary": web.facade.get_health_summary(),
            "modules": web.facade.get_module_health(),
        })

    @bp.get("/ptp")
    @require_auth
    def get_ptp():
        health = web.facade.get_module_health() or {}
        modules = {
            mid: {
                "ptp4l_offset_ns": h.get("ptp4l_offset_ns"),
                "phc2sys_offset_ns": h.get("phc2sys_offset_ns"),
                "ptp4l_freq": h.get("ptp4l_freq"),
            }
            for mid, h in health.items()
        }
        worst = _worst_ptp_ns()
        gate_ns = _ptp_gate_ns()
        return jsonify({
            "worst_offset_ns": worst,
            "start_gate_ns": gate_ns,
            "synced": worst is not None and worst <= gate_ns,
            "modules": modules,
        })

    # ------------------------------------------------------------------ #
    # event stream (Server-Sent Events)
    # ------------------------------------------------------------------ #

    @bp.get("/events")
    @require_auth
    def events():
        """A text/event-stream of typed controller events so a caller
        doesn't have to poll: `sessions` (full snapshot on any session
        change), `modules` (registry change), `alert` (typed fault --
        module offline, PTP degraded, export stall, low disk...),
        `marker` (an accepted marker). Optional `?types=a,b` filter.

        Each subscriber holds a worker thread for the life of the
        connection -- keep the number of concurrent subscribers small on
        a controller serving a lab.
        """
        wanted = None
        raw = request.args.get("types")
        if raw:
            wanted = {t.strip() for t in raw.split(",") if t.strip()}

        q = web._event_subscribe()

        def stream():
            try:
                yield ": connected\n\n"
                while True:
                    try:
                        event = q.get(timeout=15)
                    except queue.Empty:
                        yield ": keep-alive\n\n"
                        continue
                    if wanted and event.get("type") not in wanted:
                        continue
                    yield f"data: {json.dumps(mask_secret_fields(event))}\n\n"
            finally:
                web._event_unsubscribe(q)

        return Response(stream(), mimetype="text/event-stream", headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        })

    # ------------------------------------------------------------------ #
    # modules
    # ------------------------------------------------------------------ #

    @bp.get("/modules")
    @require_auth
    def list_modules():
        return jsonify({"modules": web.facade.get_modules()})

    @bp.get("/modules/<module_id>")
    @require_auth
    def get_module(module_id):
        modules = web.facade.get_modules()
        if module_id not in modules:
            return _error("not_found", f"Unknown module '{module_id}'", 404)
        return jsonify(modules[module_id])

    @bp.get("/modules/<module_id>/health")
    @require_auth
    def get_one_module_health(module_id):
        if module_id not in web.facade.get_modules():
            return _error("not_found", f"Unknown module '{module_id}'", 404)
        return jsonify(web.facade.get_module_health(module_id) or {})

    # ------------------------------------------------------------------ #
    # module config -- read the shape, write a partial update
    # ------------------------------------------------------------------ #

    def _config_state(module_id: str) -> dict:
        return (web.facade.get_module_configs() or {}).get(module_id) or {}

    @bp.get("/modules/<module_id>/config")
    @require_auth
    def get_module_config(module_id):
        """The module's last controller-confirmed config (`config`), plus
        the controller's intended `target_config` and the sync verdict
        (`config_sync_status`: SYNCED / PENDING / FAILED / UNKNOWN, with
        `config_diffs` when FAILED). `config` is the shape a PATCH body
        slots into. `_`-prefixed internal keys are hidden unless
        `?include_private=true` (they are readable but never writable)."""
        if module_id not in web.facade.get_modules():
            return _error("not_found", f"Unknown module '{module_id}'", 404)
        state = _config_state(module_id)
        true_config = state.get("true_config") or {}
        include_private = (
            request.args.get("include_private", "false").lower() == "true")
        cfg = true_config if include_private else _filter_private(true_config)
        return jsonify({
            "module_id": module_id,
            "config_sync_status": state.get("status", "UNKNOWN"),
            "config_diffs": state.get("diffs", []),
            "config": cfg,
            "target_config": state.get("target_config") or {},
        })

    @bp.patch("/modules/<module_id>/config")
    @require_auth
    def patch_module_config(module_id):
        """Deep-merge a partial config object onto the module's current
        config and push it. Body is `{section: {key: value, ...}, ...}`
        (one key or many, any number of sections) -- nested objects merge,
        scalars and lists replace. `_`-prefixed keys are dropped.

        409 `module_recording` if the module is mid-recording (parity with
        the Socket.IO save path; the /facade/send_command escape hatch
        skips this guard, this route does not). 409 `config_unavailable`
        if the module has not yet reported a config to merge onto.

        The apply is a round-trip to the module, so the response is 202
        with `config_sync_status: "PENDING"` -- poll GET .../config until
        SYNCED. `?wait=<secs>` (<=30) blocks server-side for the ack and
        returns 200 once SYNCED (still 202 if it stays pending)."""
        if module_id not in web.facade.get_modules():
            return _error("not_found", f"Unknown module '{module_id}'", 404)

        patch = request.get_json(silent=True)
        if not isinstance(patch, dict) or not patch:
            return _error(
                "invalid_request",
                "Body must be a non-empty JSON object of config keys to set",
                400)

        # Parse ?wait= before any dispatch so a bad value fails clean.
        wait_s = None
        wait_raw = request.args.get("wait")
        if wait_raw is not None:
            try:
                wait_s = min(max(float(wait_raw), 0.0), _CONFIG_WAIT_MAX_S)
            except ValueError:
                return _error(
                    "invalid_request", "'wait' must be a number of seconds", 400)

        state = _config_state(module_id)
        true_config = state.get("true_config") or {}
        if not true_config:
            return _error(
                "config_unavailable",
                "The module has not reported its current config yet; cannot "
                "compute a partial update. Retry shortly.",
                409)

        if web._config_locked_module_ids([module_id]):
            return _error(
                "module_recording",
                "Cannot change config while this module is recording -- stop "
                "the session first.",
                409)

        # A body built from a masked GET carries "***" for the password;
        # drop it so the real one (in true_config) is kept.
        patch = drop_masked_secrets(patch)
        merged = _deep_merge(
            _filter_private(true_config), _filter_private(patch))

        # Record intent (-> PENDING) then dispatch the full merged config,
        # exactly as web.py's save_module_config Socket.IO handler does.
        web.facade.set_target_module_config(module_id, merged)
        web.facade.send_command(module_id, "set_config", merged)

        status = _config_state(module_id).get("status", "PENDING")
        if wait_s is not None:
            deadline = time.monotonic() + wait_s
            while time.monotonic() < deadline:
                time.sleep(0.25)
                status = _config_state(module_id).get("status", "PENDING")
                if status not in ("PENDING", "UNKNOWN"):
                    break

        body = {
            "module_id": module_id,
            "config_sync_status": status,
            "config_diffs": _config_state(module_id).get("diffs", []),
            "applied": _filter_private(patch),
            "target_config": merged,
        }
        return jsonify(body), (200 if status == "SYNCED" else 202)

    # ------------------------------------------------------------------ #
    # TTL module -- one-shot API-triggered pulse
    # ------------------------------------------------------------------ #

    @bp.post("/modules/<module_id>/pulse")
    @require_auth
    def pulse_ttl_pin(module_id):
        """Fire a single timestamped pulse on a TTL module's output pin --
        for an external experiment controller marking a moment during an
        active recording (a closed-loop stimulus, a detected-behaviour
        marker), distinct from the bench-only test_pin reachable via the
        /facade/send_command escape hatch.

        Body: {"pin": <int>, "duration_ms": <float, optional, default 20>}.
        The pin must be configured as an output with no automatic generator
        (ttl.pins.<pin>.mode = "None") -- one already driven by
        experiment_clock/pseudorandom/interval_pulse is refused with 409 to
        avoid two threads racing the same GPIO line (the module re-checks
        this live at pulse time too, in case config and reality have
        drifted).

        Dispatches the command and returns 202 immediately -- this does
        NOT wait for or return the actual onset/offset timestamps. There is
        no ZMQ command/ack correlation mechanism yet (see CLAUDE.md "No
        correlation IDs on ZMQ commands"), so the authoritative edge times
        only exist in the module's TTL events CSV (rows tagged with a
        "[api]" suffix on pin_description), read back after export.
        """
        modules = web.facade.get_modules()
        if module_id not in modules:
            return _error("not_found", f"Unknown module '{module_id}'", 404)
        if modules[module_id].get("type") != "ttl":
            return _error(
                "wrong_module_type",
                f"Module '{module_id}' is not a TTL module", 400)

        payload = request.get_json(silent=True) or {}
        if "pin" not in payload:
            return _error("invalid_request", "Body must include \"pin\"", 400)
        try:
            pin = int(payload["pin"])
        except (TypeError, ValueError):
            return _error("invalid_request", "\"pin\" must be an integer", 400)

        try:
            duration_ms = float(payload.get("duration_ms", 20.0))
        except (TypeError, ValueError):
            return _error(
                "invalid_request", "\"duration_ms\" must be a number", 400)
        duration_ms = min(max(duration_ms, 0.0), _TTL_MAX_PULSE_MS)

        true_config = _config_state(module_id).get("true_config") or {}
        pins_cfg = (true_config.get("ttl") or {}).get("pins") or {}
        pin_cfg = pins_cfg.get(str(pin))
        if pin_cfg is None:
            return _error(
                "invalid_request",
                f"Pin {pin} is not configured on '{module_id}'", 400)
        mode = pin_cfg.get("mode")
        if mode == "input":
            return _error(
                "pin_not_output",
                f"Pin {pin} on '{module_id}' is configured as an input, not "
                f"an output", 409)
        if mode == "scheduled":
            return _error(
                "pin_busy",
                f"Pin {pin} on '{module_id}' is a scheduled pin driven by the "
                f"session protocol; manual pulses are disabled "
                f"on it", 409)
        if mode not in (None, "None", "none"):
            return _error(
                "pin_busy",
                f"Pin {pin} on '{module_id}' is driven by a running '{mode}' "
                f"generator -- set its mode to \"None\" for API-triggered "
                f"pulses", 409)

        web.facade.send_command(
            module_id, "pulse_pin", {"pin": pin, "duration_ms": duration_ms})
        return jsonify({
            "module_id": module_id,
            "pin": pin,
            "duration_ms": duration_ms,
            "dispatched": True,
        }), 202

    # ------------------------------------------------------------------ #
    # A/V sync test rig (buzzer/LED on a microphone module's GPIO,
    # docs/AV_SYNC_TEST.md)
    # ------------------------------------------------------------------ #

    def _pulse_params(data: dict, count_key: str) -> dict | tuple:
        out = {}
        for key, cast in ((count_key, int), ("interval_s", float),
                          ("pulse_ms", float)):
            if data.get(key) is not None:
                try:
                    out[key] = cast(data[key])
                except (TypeError, ValueError):
                    return _error("invalid_request", f"'{key}' must be a number", 400)
        return out

    @bp.post("/modules/<module_id>/sync_selftest")
    @require_auth
    def start_sync_selftest(module_id):
        """Run the microphone module's buzz->audio delay self-test (no
        session needed). Body (all optional): {"pulses", "interval_s",
        "pulse_ms", "calibrate", "mic_input", "external_distance_m"}. A clean run stores each AudioMoth's audio
        anchor offset unless "calibrate" is false. Returns 202; the result
        arrives as a `sync_selftest_result` event and from GET on this
        path."""
        modules = web.facade.get_modules()
        if module_id not in modules:
            return _error("not_found", f"Unknown module '{module_id}'", 404)
        if modules[module_id].get("type") != "microphone":
            return _error("wrong_module_type",
                          f"Module '{module_id}' is not a microphone module", 400)
        body = request.get_json(silent=True) or {}
        params = _pulse_params(body, "pulses")
        if isinstance(params, tuple):
            return params
        if "calibrate" in body:
            if not isinstance(body["calibrate"], bool):
                return _error("invalid_request", "'calibrate' must be true or false", 400)
            params["calibrate"] = body["calibrate"]
        if "mic_input" in body:
            if body["mic_input"] not in ("internal", "current"):
                return _error("invalid_request",
                              "'mic_input' must be 'internal' or 'current'", 400)
            params["mic_input"] = body["mic_input"]
        if "external_distance_m" in body:
            d = body["external_distance_m"]
            if (isinstance(d, bool) or not isinstance(d, (int, float))
                    or not 0 <= d <= 100):
                return _error("invalid_request",
                              "'external_distance_m' must be a number 0-100", 400)
            params["external_distance_m"] = float(d)
        web.facade.send_command(module_id, "sync_selftest", params)
        return jsonify({"module_id": module_id, "dispatched": True, **params}), 202

    @bp.get("/modules/<module_id>/sync_selftest")
    @require_auth
    def get_sync_selftest(module_id):
        """The latest sync self-test result from this module (held in
        controller memory; gone after a controller restart)."""
        result = web.facade.get_sync_selftest_result(module_id)
        if result is None:
            return _error("no_result",
                          f"No sync self-test result from '{module_id}' yet", 404)
        return jsonify(result)

    @bp.post("/sessions/<session_name>/sync_pulses")
    @require_auth
    def session_sync_pulses(session_name):
        """Fire buzzer/LED pulses during an ACTIVE session on its microphone
        module(s); each logs its edges to a CSV that exports with the
        session for tools/av_sync_check.py. Body (all optional): {"count",
        "interval_s", "pulse_ms", "module_id"}."""
        sessions = _sessions()
        if session_name not in sessions:
            return _error("not_found", f"Unknown session '{session_name}'", 404)
        session = sessions[session_name]
        if str(getattr(session, "state", "")) != "active":
            return _error("session_not_active",
                          f"Session '{session_name}' is not recording", 409)
        data = request.get_json(silent=True) or {}
        params = _pulse_params(data, "count")
        if isinstance(params, tuple):
            return params
        modules = web.facade.get_modules()
        targets = [m for m in (getattr(session, "modules", None) or [])
                   if modules.get(m, {}).get("type") == "microphone"]
        if data.get("module_id"):
            targets = [m for m in targets if m == data["module_id"]]
        if not targets:
            return _error("no_target",
                          "No microphone module in this session to fire pulses", 409)
        for m in targets:
            web.facade.send_command(m, "sync_pulses", params)
        return jsonify({"session": session_name, "modules": targets,
                        "dispatched": True, **params}), 202

    # ------------------------------------------------------------------ #
    # system -- controller self-update (admin password only)
    # ------------------------------------------------------------------ #

    @bp.get("/system/update")
    @require_auth
    def system_update_info():
        """Whether the controller can `git pull` (a usable checkout on a
        named branch with an `origin` remote), and which branch it would
        pull. The precondition for POST /system/update."""
        from src.controller import system_update as su
        return jsonify(su.git_checkout_info())

    @bp.post("/system/update")
    @require_admin
    def system_update():
        """`git fetch` + hard-reset the controller checkout to
        `origin/<current branch>`, stage the module package, and optionally
        rebuild+restart the controller and/or tell every module to pull.

        Body (all optional):
          `apply_controller` (bool, default true)  -- pip + frontend build +
                                                      `systemctl restart`
          `deploy_modules`   (bool, default false) -- send `update_saviour`
                                                      to every module first

        Only ever pulls the checkout's own already-configured origin/branch
        -- no caller-supplied URL or ref. Requires the **admin password**
        (not a scoped token): it deploys code fleet-wide. The controller is
        snapshotted first (revertible from the web UI).

        `202` when `apply_controller` (a restart is imminent -- this
        connection drops mid-response); `200` otherwise. `409` if there is no
        usable git checkout, or (`session_active`) if `deploy_modules` is
        set while a session is active or anything records; `500` on a git
        error."""
        from src.controller import system_update as su

        data = request.get_json(silent=True) or {}
        apply_controller = data.get("apply_controller", True)
        deploy_modules = bool(data.get("deploy_modules", False))

        if deploy_modules:
            # Every module restarts on an update: never mid-session.
            st = web.facade.get_system_state()
            if st.get("sessions_active") or st.get("recording"):
                return _error(
                    "session_active",
                    "A session is recording: modules would restart mid-session. "
                    "Stop it first, or deploy with deploy_modules false.", 409)

        info = su.git_checkout_info()
        if not info.get("available"):
            return _error(
                "update_unavailable",
                info.get("reason", "no usable git checkout on this device"), 409)
        branch = info["branch"]
        version = _running_version()

        su.snapshot("pre-rest-git-update", version)
        try:
            res = su.pull_and_reset(branch)
        except subprocess.CalledProcessError as exc:
            msg = (exc.stderr or exc.stdout or str(exc)).strip() or "git failed"
            return _error("git_failed", msg, 500)
        except Exception as exc:  # noqa: BLE001  -- timeout, git missing, ...
            return _error("git_failed", str(exc), 500)

        su.stage_zip(version=version)

        modules_notified = 0
        if deploy_modules:
            try:
                ip = web.facade.controller.network.ip
            except Exception:
                ip = "localhost"
            web.facade.restart_rig_grace()
            modules_notified = su.notify_modules(
                web.facade.send_command,
                list(web.facade.get_modules().keys()),
                f"http://{ip}:5000")
            # Same event as the web UI's deploy, so an open System page shows
            # the update modal (per-module progress) for an API deploy too.
            try:
                web.socketio.emit("deploy_update_status", {
                    "stage": "modules_notified", "count": modules_notified})
            except Exception:  # noqa: BLE001 -- best-effort UI notice
                pass

        body = {
            "branch": branch,
            "old_commit": res["old_commit"],
            "new_commit": res["new_commit"],
            "modules_notified": modules_notified,
            "applying": bool(apply_controller),
        }
        if apply_controller:
            threading.Thread(
                target=su.build_and_restart, daemon=True,
                name="rest-system-update").start()
            return jsonify(body), 202
        return jsonify(body), 200

    # ------------------------------------------------------------------ #
    # exports
    # ------------------------------------------------------------------ #

    @bp.get("/exports")
    @require_auth
    def get_exports():
        sessions = list(_sessions().values())
        return jsonify({
            "exported_recordings": web.get_exported_recordings(),
            "pending_exports": sum(
                getattr(s, "pending_exports", 0) for s in sessions),
            "failed_exports": sum(
                getattr(s, "total_exports_failed", 0) for s in sessions),
        })

    # ------------------------------------------------------------------ #
    # sessions -- read
    # ------------------------------------------------------------------ #

    @bp.get("/sessions")
    @require_auth
    def list_sessions():
        return jsonify(
            {"sessions": {n: asdict(s) for n, s in _sessions().items()}})

    @bp.get("/sessions/<session_name>")
    @require_auth
    def get_session(session_name):
        if session_name not in _sessions():
            return _error(
                "not_found", f"Unknown session '{session_name}'", 404)
        return jsonify(_session_dict(session_name))

    # ------------------------------------------------------------------ #
    # sessions -- lifecycle
    # ------------------------------------------------------------------ #

    @bp.post("/sessions")
    @require_auth
    def create_session():
        data = request.get_json(silent=True) or {}
        name = str(data.get("name") or "").strip()
        if not name:
            return _error("invalid_request", "'name' is required", 400)
        target = data.get("target") or "all"

        nas_error = web._check_nas_free_space()
        if nas_error:
            return _error("share_unavailable", nas_error, 503)

        # Every module on the controller's build, unless the caller accepts
        # a mixed rig (plans/module-version-sync.md).
        if not data.get("allow_mixed_builds"):
            ids = list((web.facade.get_modules_by_target(target) or {}).keys())
            mixed = web.facade.modules_on_other_builds(ids)
            if mixed:
                return _error(
                    "modules_behind",
                    "Not on the controller's build (being updated, failed to "
                    f"update or pinned): {', '.join(mixed)}. Wait for them, or "
                    "pass allow_mixed_builds: true.", 409)

        result = web.facade.create_session(
            name, target,
            data.get("duration_minutes"),
            data.get("researcher") or None,
            unattended=bool(data.get("unattended")),
            protocol_name=data.get("protocol") or None,
            ephys=bool(data.get("ephys")),
            external_sync=data.get("external_sync") or None,
        )
        if not result or not result.get("success"):
            return _error(
                "session_rejected",
                (result or {}).get("error", "Could not create session"),
                409,
            )

        session_name = result["session_name"]
        web._write_session_metadata(session_name, target)

        body = _session_dict(session_name)
        rig_warnings = result.get("rig_warnings") or []
        if data.get("autostart"):
            start = web.facade.force_start_session(session_name)
            body = _session_dict(session_name)
            if not start or not start.get("success"):
                body["autostart_error"] = (start or {}).get(
                    "error", "Could not start session")
        body["rig_warnings"] = rig_warnings
        return jsonify(body), 201

    @bp.post("/sessions/<session_name>/stop")
    @require_auth
    def stop_session(session_name):
        if session_name not in _sessions():
            return _error(
                "not_found", f"Unknown session '{session_name}'", 404)
        web.facade.stop_session(session_name)
        return jsonify(_session_dict(session_name))

    @bp.post("/sessions/<session_name>/pause")
    @require_auth
    def pause_session(session_name):
        if session_name not in _sessions():
            return _error(
                "not_found", f"Unknown session '{session_name}'", 404)
        result = web.facade.pause_session(session_name)
        if not result or not result.get("success"):
            return _error(
                "pause_rejected",
                (result or {}).get("error", "Could not pause session"),
                409,
            )
        return jsonify(_session_dict(session_name))

    @bp.post("/sessions/<session_name>/resume")
    @require_auth
    def resume_session(session_name):
        if session_name not in _sessions():
            return _error(
                "not_found", f"Unknown session '{session_name}'", 404)
        result = web.facade.resume_session(session_name)
        if not result or not result.get("success"):
            return _error(
                "resume_rejected",
                (result or {}).get("error", "Could not resume session"),
                409,
            )
        return jsonify(_session_dict(session_name))

    @bp.post("/sessions/<session_name>/marker")
    @require_auth
    def add_marker(session_name):
        """Append a labelled event marker to the session's markers.csv.
        Body: {"label": str (required), "source"?: str, "t"?: number}
        where `t` is the caller's own epoch time for the event, in
        seconds (as from time.time()). The controller's receive time is
        always recorded too."""
        if session_name not in _sessions():
            return _error(
                "not_found", f"Unknown session '{session_name}'", 404)
        data = request.get_json(silent=True) or {}
        label = str(data.get("label") or "").strip()
        if not label:
            return _error("invalid_request", "'label' is required", 400)

        client_wall_ns = None
        if data.get("t") is not None:
            try:
                client_wall_ns = int(float(data["t"]) * 1_000_000_000)
            except (TypeError, ValueError):
                return _error(
                    "invalid_request",
                    "'t' must be a number (epoch seconds)", 400)

        result = web.facade.add_marker(
            session_name, label, data.get("source") or None, client_wall_ns)
        if not result.get("success"):
            return _error(
                "marker_rejected",
                result.get("error", "Could not record marker"), 409)
        web._publish_api_event("marker", {
            "session": session_name, "label": label,
            "recv_wall_ns": result["recv_wall_ns"],
        })
        return jsonify(result), 201

    @bp.get("/sessions/<session_name>/markers")
    @require_auth
    def get_markers(session_name):
        """Read back the session's markers.csv as JSON. `?since=` (epoch
        seconds) filters to markers at/after that time; `?limit=` keeps
        only the most recent N."""
        if session_name not in _sessions():
            return _error(
                "not_found", f"Unknown session '{session_name}'", 404)
        since_ns = None
        if request.args.get("since"):
            try:
                since_ns = int(float(request.args["since"]) * 1_000_000_000)
            except ValueError:
                return _error(
                    "invalid_request",
                    "'since' must be a number (epoch seconds)", 400)
        limit = None
        if request.args.get("limit"):
            try:
                limit = max(0, int(request.args["limit"]))
            except ValueError:
                return _error(
                    "invalid_request", "'limit' must be an integer", 400)
        result = web.facade.get_markers(session_name, since_ns, limit)
        if not result.get("success"):
            return _error(
                "markers_unavailable",
                result.get("error", "Could not read markers"), 500)
        return jsonify({
            "markers": result["markers"], "count": result["count"]})

    @bp.delete("/sessions/<session_name>")
    @require_auth
    def delete_session(session_name):
        files = request.args.get("files", "true").lower() != "false"
        force = request.args.get("force", "false").lower() == "true"
        result = web.facade.delete_session(session_name, files, force)
        if result.get("error"):
            msg = result["error"]
            status = 404 if msg.startswith("Unknown session") else 409
            extra = {}
            if result.get("export_warning"):
                extra = {
                    "export_warning": True,
                    "pending_exports": result.get("pending_exports"),
                    "total_exports_failed": result.get("total_exports_failed"),
                    "export_failed_modules": result.get("export_failed_modules", []),
                }
            return _error("delete_rejected", msg, status, **extra)
        return jsonify({"deleted": True, "session_name": session_name})

    # ------------------------------------------------------------------ #
    # API token management (admin password only, never an API token)
    # ------------------------------------------------------------------ #

    @bp.get("/tokens")
    @require_admin
    def list_tokens():
        return jsonify({"tokens": web.list_api_tokens()})

    @bp.post("/tokens")
    @require_admin
    def create_token():
        data = request.get_json(silent=True) or {}
        result = web.mint_api_token(
            str(data.get("name") or ""), readonly=bool(data.get("readonly")))
        if not result.get("success"):
            status = 409 if "already exists" in result.get("error", "") else 400
            return _error("token_rejected", result["error"], status)
        return jsonify({
            "name": result["name"],
            "token": result["token"],
            "created": result["created"],
            "readonly": result["readonly"],
        }), 201

    @bp.delete("/tokens/<name>")
    @require_admin
    def delete_token(name):
        result = web.revoke_api_token(name)
        if not result.get("success"):
            return _error("not_found", result["error"], 404)
        return jsonify({"revoked": True, "name": name})

    return bp
