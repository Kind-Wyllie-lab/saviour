"""
Tests for src/controller/web.py.

Covers Tier 1 (pure helper functions -- no Flask, no I/O), Tier 2 (plain HTTP
routes, exercised via Flask's test client), and Tier 3 (Socket.IO event
handlers, exercised via Flask-SocketIO's test client with self.facade
mocked). System-mutating code that shells out (NAS mount, deploy_update,
reboot/shutdown, timedatectl) is deliberately out of scope -- that needs
subprocess mocked too and belongs in a separate test module.
"""

import io
import json
import os
import queue
import re
import tempfile
import time
import zipfile
from collections import deque
from unittest.mock import MagicMock, call, patch

import pytest

from src.controller import compose
from src.controller.dashboard_views import DashboardViewStore
from src.controller.fonts import FontStore
from src.controller.recording import RecordingSession
from src.controller.web import (
    Web,
    _filter_private_keys,
    _list_dir_backups,
    _prune_dir_backups,
    _QueueStream,
    _sanitise_config_dict,
)


def _make_config(**overrides) -> MagicMock:
    """MagicMock Config whose .get() resolves dotted keys from `overrides`,
    falling back to the caller's own default otherwise."""
    cfg = MagicMock()
    cfg.get.side_effect = lambda key, default=None: overrides.get(key, default)
    return cfg


def _make_web(**config_overrides) -> Web:
    """A Web instance with no facade attached -- fine for Tier 1/2 tests,
    none of which touch self.facade. Assign web.facade = MagicMock()
    yourself for anything that does."""
    config_overrides.setdefault("interface.web_interface_port", 5000)
    return Web(_make_config(**config_overrides))


def _download_qs(web) -> str:
    """A valid ?token=... query string for the session download routes,
    which require one minted via _issue_download_token (normally handed
    out over an authenticated Socket.IO connection -- see
    request_download_token)."""
    return f"?token={web._issue_download_token()}"


# ---------------------------------------------------------------------------
# Tier 1: pure helper functions
# ---------------------------------------------------------------------------

class TestSanitiseConfigDict:
    def test_redacts_sensitive_keys_by_substring(self):
        result = _sanitise_config_dict({
            "username": "bob",
            "share_password": "hunter2",
            "api_token": "abc123",
            "nested": {"credential": "xyz", "fps": 30},
        })
        assert result == {
            "username": "bob",
            "share_password": "***",
            "api_token": "***",
            "nested": {"credential": "***", "fps": 30},
        }


class TestFilterPrivateKeys:
    def test_strips_underscore_prefixed_keys_recursively(self):
        result = _filter_private_keys({
            "camera": {"fps": 30, "_codec": "h264"},
            "_communication": {"ip": "10.0.0.1"},
            "name": "cam1",
        })
        assert result == {"camera": {"fps": 30}, "name": "cam1"}


class TestControllerBackupHelpers:
    """Pure fs helpers behind the controller self-update snapshot/revert
    feature. The rsync/systemctl parts (_snapshot_controller, the
    revert_controller_update handler) shell out and stay out of scope per
    this module's docstring."""

    def _make_backup(self, root, name, meta=None):
        d = os.path.join(root, name)
        os.makedirs(d)
        if meta is not None:
            with open(os.path.join(d, ".backup_meta.json"), "w") as f:
                json.dump(meta, f)
        return d

    def test_missing_dir_returns_empty_list(self):
        assert _list_dir_backups("/no/such/dir") == []

    def test_lists_newest_first_by_name_and_reads_meta(self):
        with tempfile.TemporaryDirectory() as root:
            self._make_backup(root, "20260101T000000Z_v1",
                              {"version": "v1", "created_at": "a",
                               "reason": "pre-zip-update"})
            self._make_backup(root, "20260201T000000Z_v2",
                              {"version": "v2", "created_at": "b",
                               "reason": "pre-git-update"})
            got = _list_dir_backups(root)
            assert [b["name"] for b in got] == [
                "20260201T000000Z_v2", "20260101T000000Z_v1"]
            assert got[0]["version"] == "v2"
            assert got[0]["reason"] == "pre-git-update"

    def test_backup_without_meta_yields_none_fields(self):
        with tempfile.TemporaryDirectory() as root:
            self._make_backup(root, "20260101T000000Z_v1", meta=None)
            (entry,) = _list_dir_backups(root)
            assert entry["name"] == "20260101T000000Z_v1"
            assert entry["version"] is None
            assert entry["reason"] is None

    def test_corrupt_meta_json_is_tolerated(self):
        with tempfile.TemporaryDirectory() as root:
            d = self._make_backup(root, "20260101T000000Z_v1", meta=None)
            with open(os.path.join(d, ".backup_meta.json"), "w") as f:
                f.write("{not json")
            (entry,) = _list_dir_backups(root)
            assert entry["version"] is None

    def test_prune_keeps_only_the_n_newest_and_returns_removed(self):
        with tempfile.TemporaryDirectory() as root:
            for i in range(1, 6):
                self._make_backup(root, f"2026010{i}T000000Z_v{i}",
                                  {"version": f"v{i}"})
            removed = _prune_dir_backups(root, keep=2)
            assert sorted(removed) == [
                "20260101T000000Z_v1", "20260102T000000Z_v2",
                "20260103T000000Z_v3"]
            assert [b["name"] for b in _list_dir_backups(root)] == [
                "20260105T000000Z_v5", "20260104T000000Z_v4"]

    def test_prune_noop_when_within_limit(self):
        with tempfile.TemporaryDirectory() as root:
            self._make_backup(root, "20260101T000000Z_v1", {"version": "v1"})
            assert _prune_dir_backups(root, keep=3) == []
            assert len(_list_dir_backups(root)) == 1


class TestGenerateExperimentName:
    def test_no_metadata_falls_back_to_no_name(self):
        web = _make_web()
        assert web._generate_experiment_name() == "NO-NAME"

    def test_joins_populated_fields_in_fixed_order(self):
        web = _make_web()
        web.experiment_metadata.update({
            "experiment": "startle", "rat_id": "R42", "stage": "1", "trial": "3",
            "strain": "C57BL/6",  # excluded from the name on purpose
        })
        assert web._generate_experiment_name() == "startle-R42-1-3"

    def test_skips_empty_fields(self):
        web = _make_web()
        web.experiment_metadata.update({"experiment": "startle", "trial": "2"})
        assert web._generate_experiment_name() == "startle-2"


class TestAdminPassword:
    def test_first_check_generates_and_persists_password(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            web = _make_web()
            web._ADMIN_CREDENTIALS_FILE = os.path.join(tmpdir, "admin_credentials")

            password = web._get_or_create_admin_password()

            assert web._check_admin_password(password) is True
            assert web._check_admin_password("wrong") is False
            # Second call must reuse the persisted password, not generate a new one
            assert web._get_or_create_admin_password() == password

    def test_first_use_writes_the_documented_default(self):
        from src.controller.web import DEFAULT_ADMIN_PASSWORD
        with tempfile.TemporaryDirectory() as tmpdir:
            web = _make_web()
            web._ADMIN_CREDENTIALS_FILE = os.path.join(tmpdir, "admin_credentials")

            assert web._get_or_create_admin_password() == DEFAULT_ADMIN_PASSWORD
            assert web._admin_password_is_default() is True

    def test_changed_or_older_random_password_is_not_default(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            web = _make_web()
            web._ADMIN_CREDENTIALS_FILE = os.path.join(tmpdir, "admin_credentials")
            web._write_admin_password("0123456789abcdef0123456789abcdef")

            assert web._admin_password_is_default() is False


class TestQueueStream:
    def test_write_feeds_bytes_into_queue_in_order(self):
        q = queue.SimpleQueue()
        stream = _QueueStream(q)

        stream.write(b"hello ")
        stream.write(b"world")

        assert q.get() == b"hello "
        assert q.get() == b"world"

    def test_writable_but_not_seekable_or_readable(self):
        stream = _QueueStream(queue.SimpleQueue())
        assert stream.writable() is True
        assert stream.seekable() is False
        assert stream.readable() is False


# ---------------------------------------------------------------------------
# Tier 2: plain HTTP routes, no facade required
# ---------------------------------------------------------------------------

class TestServeReactApp:
    def _client_with_static(self, tmpdir):
        web = _make_web()
        web.app.static_folder = tmpdir
        with open(os.path.join(tmpdir, "index.html"), "w") as f:
            f.write("<html>spa shell</html>")
        with open(os.path.join(tmpdir, "asset.js"), "w") as f:
            f.write("console.log('hi')")
        return web.app.test_client()

    def test_root_serves_index_html(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            resp = self._client_with_static(tmpdir).get("/")
            try:
                assert resp.status_code == 200
                assert b"spa shell" in resp.data
            finally:
                resp.close()  # release the file handle before tmpdir cleanup (Windows)

    def test_existing_file_served_directly(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            resp = self._client_with_static(tmpdir).get("/asset.js")
            try:
                assert resp.status_code == 200
                assert b"console.log" in resp.data
            finally:
                resp.close()

    def test_unknown_path_falls_back_to_index_html(self):
        """Client-side routes (e.g. /settings) aren't real files -- the SPA
        shell must be served so the frontend router can take over."""
        with tempfile.TemporaryDirectory() as tmpdir:
            resp = self._client_with_static(tmpdir).get("/settings")
            try:
                assert resp.status_code == 200
                assert b"spa shell" in resp.data
            finally:
                resp.close()

    def test_multi_segment_client_route_falls_back_to_index_html(self):
        """Regression test for a live bug report: refreshing/deep-linking a
        multi-segment client-side route (e.g. /recording/sessions/<name>)
        404'd. Flask's own auto-registered static route already matches
        multi-segment paths (it uses the <path:...> converter), and used to
        shadow this app's catch-all entirely for any 2+-segment URL since
        the catch-all only matched a single segment -- fixed by disabling
        Flask's auto static route (static_folder=None) so this app's own
        serve() is the only route handling anything under '/'."""
        with tempfile.TemporaryDirectory() as tmpdir:
            resp = self._client_with_static(tmpdir).get("/recording/sessions/Crumb-141343")
            try:
                assert resp.status_code == 200
                assert b"spa shell" in resp.data
            finally:
                resp.close()


class TestDownloadSessionFile:
    def _web_with_session(self, tmpdir):
        session_dir = os.path.join(tmpdir, "session1")
        os.makedirs(session_dir)
        with open(os.path.join(session_dir, "data.txt"), "w") as f:
            f.write("recorded data")
        return _make_web(**{"export.mount_path": tmpdir})

    def _client_with_session(self, tmpdir):
        return self._web_with_session(tmpdir).app.test_client()

    def test_missing_token_is_unauthorized(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            resp = self._client_with_session(tmpdir).get(
                "/api/sessions/session1/download/data.txt"
            )
            assert resp.status_code == 401

    def test_invalid_token_is_unauthorized(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            resp = self._client_with_session(tmpdir).get(
                "/api/sessions/session1/download/data.txt?token=not-a-real-token"
            )
            assert resp.status_code == 401

    def test_rejects_invalid_session_name(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            web = self._web_with_session(tmpdir)
            resp = web.app.test_client().get(
                f"/api/sessions/bad!name/download/data.txt{_download_qs(web)}"
            )
            assert resp.status_code == 400

    def test_downloads_existing_file(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            web = self._web_with_session(tmpdir)
            resp = web.app.test_client().get(
                f"/api/sessions/session1/download/data.txt{_download_qs(web)}"
            )
            try:
                assert resp.status_code == 200
                assert resp.data == b"recorded data"
            finally:
                resp.close()  # release the file handle before tmpdir cleanup (Windows)

    def test_missing_file_returns_404(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            web = self._web_with_session(tmpdir)
            resp = web.app.test_client().get(
                f"/api/sessions/session1/download/missing.txt{_download_qs(web)}"
            )
            assert resp.status_code == 404

    def test_path_traversal_outside_session_dir_is_forbidden(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            with open(os.path.join(tmpdir, "outside.txt"), "w") as f:
                f.write("should not be reachable")
            web = self._web_with_session(tmpdir)
            resp = web.app.test_client().get(
                f"/api/sessions/session1/download/../outside.txt{_download_qs(web)}"
            )
            assert resp.status_code == 403

    def test_folder_path_returns_zip_of_that_subtree_only(self):
        """The FileTree browser lets an operator click a folder (e.g. a
        per-module folder) -- hitting the same download URL for a directory
        instead of a file must zip just that subtree, not the whole
        session, and not silently 404 like a bare-file lookup would."""
        with tempfile.TemporaryDirectory() as tmpdir:
            session_dir = os.path.join(tmpdir, "session1")
            os.makedirs(os.path.join(session_dir, "20260821", "camera_a"))
            os.makedirs(os.path.join(session_dir, "20260821", "camera_b"))
            with open(os.path.join(session_dir, "20260821", "camera_a", "rec.ts"), "w") as f:
                f.write("cam a data")
            with open(os.path.join(session_dir, "20260821", "camera_b", "rec.ts"), "w") as f:
                f.write("cam b data")

            web = _make_web(**{"export.mount_path": tmpdir})
            resp = web.app.test_client().get(
                f"/api/sessions/session1/download/20260821/camera_a{_download_qs(web)}"
            )

            assert resp.status_code == 200
            assert resp.mimetype == "application/zip"
            assert resp.headers["Content-Disposition"] == \
                'attachment; filename="session1-20260821-camera_a.zip"'
            with zipfile.ZipFile(io.BytesIO(resp.data)) as zf:
                assert zf.namelist() == ["rec.ts"]
                assert zf.read("rec.ts") == b"cam a data"


class TestDownloadSessionZip:
    def test_missing_token_is_unauthorized(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            web = _make_web(**{"export.mount_path": tmpdir})
            resp = web.app.test_client().get("/api/sessions/session1/download")
            assert resp.status_code == 401

    def test_rejects_invalid_session_name(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            web = _make_web(**{"export.mount_path": tmpdir})
            url = f"/api/sessions/bad!name/download{_download_qs(web)}"
            resp = web.app.test_client().get(url)
            assert resp.status_code == 400

    def test_missing_session_returns_404(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            web = _make_web(**{"export.mount_path": tmpdir})
            url = f"/api/sessions/does_not_exist/download{_download_qs(web)}"
            resp = web.app.test_client().get(url)
            assert resp.status_code == 404

    def test_zips_session_directory_contents(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            session_dir = os.path.join(tmpdir, "session1")
            os.makedirs(session_dir)
            with open(os.path.join(session_dir, "data.txt"), "w") as f:
                f.write("recorded data")

            web = _make_web(**{"export.mount_path": tmpdir})
            url = f"/api/sessions/session1/download{_download_qs(web)}"
            resp = web.app.test_client().get(url)

            assert resp.status_code == 200
            assert resp.mimetype == "application/zip"
            with zipfile.ZipFile(io.BytesIO(resp.data)) as zf:
                assert zf.namelist() == ["data.txt"]
                assert zf.read("data.txt") == b"recorded data"


class TestFacadeRestRoutes:
    """GET routes under _register_rest_facade_routes -- for external
    scripts (e.g. a Matlab experiment controller), not the browser
    frontend, so they check an Authorization: Bearer <password> header
    rather than a Socket.IO login (see _check_bearer_auth)."""

    def _web_with_password(self, tmpdir):
        web = _make_web()
        web.facade = MagicMock()
        web._ADMIN_CREDENTIALS_FILE = os.path.join(tmpdir, "admin_credentials")
        password = web._get_or_create_admin_password()
        return web, password

    def test_list_modules_blocked_without_header(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            web, _ = self._web_with_password(tmpdir)
            resp = web.app.test_client().get("/facade/list_modules")
            assert resp.status_code == 401

    def test_list_modules_blocked_with_wrong_password(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            web, _ = self._web_with_password(tmpdir)
            resp = web.app.test_client().get(
                "/facade/list_modules", headers={"Authorization": "Bearer wrong"}
            )
            assert resp.status_code == 401

    def test_list_modules_succeeds_with_correct_password(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            web, password = self._web_with_password(tmpdir)
            web.facade.get_modules.return_value = {"cam1": {"type": "camera"}}
            resp = web.app.test_client().get(
                "/facade/list_modules", headers={"Authorization": f"Bearer {password}"}
            )
            assert resp.status_code == 200
            assert resp.get_json() == {"modules": {"cam1": {"type": "camera"}}}

    def test_module_health_blocked_without_header(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            web, _ = self._web_with_password(tmpdir)
            resp = web.app.test_client().get("/facade/module_health")
            assert resp.status_code == 401

    def test_module_health_succeeds_with_correct_password(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            web, password = self._web_with_password(tmpdir)
            web.facade.get_module_health.return_value = {"cam1": "ok"}
            resp = web.app.test_client().get(
                "/facade/module_health", headers={"Authorization": f"Bearer {password}"}
            )
            assert resp.status_code == 200
            assert resp.get_json() == {"cam1": "ok"}

    def test_exported_recordings_blocked_without_header(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            web, _ = self._web_with_password(tmpdir)
            resp = web.app.test_client().get("/facade/exported_recordings")
            assert resp.status_code == 401

    def test_exported_recordings_succeeds_with_correct_password(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            web, password = self._web_with_password(tmpdir)
            web.get_exported_recordings = MagicMock(return_value=["rec1.mp4"])
            headers = {"Authorization": f"Bearer {password}"}
            resp = web.app.test_client().get(
                "/facade/exported_recordings", headers=headers
            )
            assert resp.status_code == 200
            assert resp.get_json() == {"exported_recordings": ["rec1.mp4"]}


# ---------------------------------------------------------------------------
# Tier 3: Socket.IO event handlers -- self.facade mocked, no real modules
# ---------------------------------------------------------------------------

def _make_web_with_facade(**config_overrides):
    """A Web instance with a MagicMock facade wired up. get_modules() must
    return a real dict (not a bare MagicMock) since handle_connect iterates
    it as soon as a client connects."""
    web = _make_web(**config_overrides)
    facade = MagicMock()
    facade.get_modules.return_value = {}
    web.facade = facade
    return web, facade


def _connected_client(web):
    """Connect a Socket.IO test client and drain the connect-time emits
    (client_ip, modules_update, experiment_name_update) so each test only
    sees events produced by the action it's actually exercising."""
    client = web.socketio.test_client(web.app)
    client.get_received()
    return client


def _login(web, client, tmpdir) -> str:
    """Log the test client in and return the admin password used, so tests
    can also drive the authenticated branch of a handler."""
    web._ADMIN_CREDENTIALS_FILE = os.path.join(tmpdir, "admin_credentials")
    password = web._get_or_create_admin_password()
    client.emit("login", {"password": password})
    client.get_received()
    return password


class TestConnectHandler:
    """The 'connect' handler's own emits -- covers the event-name/payload-
    shape mismatch fixed 2026-08-26: it previously emitted a singular
    'module_update' event wrapped as {"modules": ...}, which no frontend
    code has ever listened for (useModules.js listens for plural
    'modules_update' with the raw dict), so a reconnecting client never got
    a proactive module/readiness refresh -- it silently depended on some
    later real state change to trigger a fresh broadcast."""

    def test_connect_emits_modules_update_with_current_modules(self):
        web, facade = _make_web_with_facade()
        facade.get_modules.return_value = {"cam1": {"type": "camera"}}

        client = web.socketio.test_client(web.app)
        received = client.get_received()

        modules_events = [e for e in received if e["name"] == "modules_update"]
        assert len(modules_events) == 1
        assert modules_events[0]["args"][0] == {"cam1": {"type": "camera"}}


def _last(received, name):
    """Payload of the last ``name`` event ({} if it had none), or None."""
    events = [e for e in received if e["name"] == name]
    if not events:
        return None
    args = events[-1]["args"]
    return args[0] if args else {}


class TestConnectedClients:
    """clients_update: who else has the UI open, and as guest or admin."""

    def test_connect_sends_self_id_and_client_list(self):
        web, _ = _make_web_with_facade()
        client = web.socketio.test_client(web.app)
        rec = client.get_received()
        me = _last(rec, "client_self")["id"]
        clients = _last(rec, "clients_update")["clients"]
        assert [c["id"] for c in clients] == [me]
        assert clients[0]["admin"] is False
        assert clients[0]["via_proxy"] is False
        assert "client_ip" not in {e["name"] for e in rec}

    def test_self_id_is_not_the_sid(self):
        web, _ = _make_web_with_facade()
        client = web.socketio.test_client(web.app)
        me = _last(client.get_received(), "client_self")["id"]
        assert me not in web._clients and len(me) == 12

    def test_second_client_and_disconnect_are_broadcast(self):
        web, _ = _make_web_with_facade()
        a = _connected_client(web)
        b = _connected_client(web)
        assert len(_last(a.get_received(), "clients_update")["clients"]) == 2
        b.disconnect()
        assert len(_last(a.get_received(), "clients_update")["clients"]) == 1
        assert len(web._clients) == 1

    def test_login_and_logout_change_admin_flag(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            web, _ = _make_web_with_facade()
            watcher = _connected_client(web)
            client = _connected_client(web)
            _login(web, client, tmpdir)
            clients = _last(watcher.get_received(), "clients_update")["clients"]
            assert sum(c["admin"] for c in clients) == 1

            client.emit("logout")
            assert _last(client.get_received(), "logout_success") is not None
            clients = _last(watcher.get_received(), "clients_update")["clients"]
            assert not any(c["admin"] for c in clients)
            # The connection really lost admin rights, not just the flag.
            client.emit("remove_module", {"id": "m1"})
            assert _last(client.get_received(), "auth_required") is not None

    def test_forwarded_for_is_used_behind_a_proxy(self):
        web, _ = _make_web_with_facade()
        client = web.socketio.test_client(
            web.app, headers={"X-Forwarded-For": "100.64.0.9, 10.0.0.1"})
        clients = _last(client.get_received(), "clients_update")["clients"]
        assert clients[0]["ip"] == "100.64.0.9"
        assert clients[0]["via_proxy"] is True

    def test_get_clients_replies_only_to_caller(self):
        web, _ = _make_web_with_facade()
        a = _connected_client(web)
        b = _connected_client(web)
        a.get_received()
        b.emit("get_clients")
        assert len(_last(b.get_received(), "clients_update")["clients"]) == 2
        assert _last(a.get_received(), "clients_update") is None


class TestReadOnlySocketIOHandlers:
    """Handlers that only read facade state -- no auth required."""

    def test_get_system_state_emits_facade_state(self):
        web, facade = _make_web_with_facade()
        facade.get_system_state.return_value = {"recording": True, "sessions": 1}
        client = _connected_client(web)

        client.emit("get_system_state")

        received = client.get_received()
        assert received[0]["name"] == "system_state"
        assert received[0]["args"][0] == {"recording": True, "sessions": 1}

    def test_get_modules_emits_modules_update(self):
        web, facade = _make_web_with_facade()
        facade.get_modules.return_value = {"cam1": {"type": "camera"}}
        client = _connected_client(web)

        client.emit("get_modules")

        received = client.get_received()
        assert received[0]["name"] == "modules_update"
        assert received[0]["args"][0] == {"cam1": {"type": "camera"}}

    def test_module_list_logs_never_carry_the_share_password(self):
        # Both the connect handler and get_modules logged the full module
        # dicts, config and export.share_password included (seen in the
        # habitat controller's journal 2026-11-16).
        web, facade = _make_web_with_facade()
        facade.get_modules.return_value = {"cam1": {
            "type": "camera",
            "config": {"export": {"share_password": "s3cret-pw"}}}}
        web.logger = MagicMock()

        client = web.socketio.test_client(web.app)
        client.emit("get_modules")

        logged = " ".join(str(c) for c in web.logger.method_calls)
        assert "cam1" in logged
        assert "s3cret-pw" not in logged

    def test_get_module_health_emits_health_update(self):
        web, facade = _make_web_with_facade()
        facade.get_module_health.return_value = {"cam1": "ok"}
        client = _connected_client(web)

        client.emit("get_module_health")

        received = client.get_received()
        assert received[0]["name"] == "module_health_update"
        assert received[0]["args"][0] == {"module_health": {"cam1": "ok"}}

    def test_get_recording_sessions_emits_serialized_dataclasses(self):
        web, facade = _make_web_with_facade()
        facade.get_recording_sessions.return_value = {
            "sess1": RecordingSession(session_name="sess1", target="cam1"),
        }
        client = _connected_client(web)

        client.emit("get_recording_sessions")

        received = client.get_received()
        assert received[0]["name"] == "recording_sessions"
        assert received[0]["args"][0]["sess1"]["session_name"] == "sess1"
        assert received[0]["args"][0]["sess1"]["target"] == "cam1"

    def test_get_controller_config_emits_config(self):
        web, facade = _make_web_with_facade()
        facade.get_config.return_value = {"interface": {"web_interface_port": 5000}}
        client = _connected_client(web)

        client.emit("get_controller_config")

        received = client.get_received()
        assert received[0]["name"] == "controller_config_response"
        # _controller_config_payload() always injects the on-disk custom
        # themes and fonts lists (empty here) alongside the persisted config.
        assert received[0]["args"][0]["config"] == {
            "interface": {"web_interface_port": 5000},
            "frontend": {"custom_themes": [], "custom_fonts": []},
        }


class TestFonts:
    """/api/fonts upload, /fonts/<id>/<file> serving, delete_custom_font."""

    WOFF2 = b"wOF2" + bytes(60)

    def _web(self, tmpdir):
        web, facade = _make_web_with_facade()
        facade.get_config.return_value = {}
        web.font_store = FontStore(os.path.join(tmpdir, "fonts"))
        return web

    def _upload(self, web, meta, files, token=True):
        data = {"meta": json.dumps(meta)}
        for key, blob in files.items():
            data[key] = (io.BytesIO(blob), f"{key}.woff2")
        qs = _download_qs(web) if token else ""
        return web.app.test_client().post(f"/api/fonts{qs}", data=data,
                                          content_type="multipart/form-data")

    def test_upload_requires_token(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            web = self._web(tmpdir)
            resp = self._upload(web, {"name": "Inter", "faces": [{"field": "f0"}]},
                                {"f0": self.WOFF2}, token=False)
            assert resp.status_code == 401
            assert web.font_store.list() == []

    def test_upload_saves_and_broadcasts_then_serves_file(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            web = self._web(tmpdir)
            client = _connected_client(web)
            resp = self._upload(web, {"name": "Inter", "faces": [
                {"field": "f0", "weight": "100 900"}]}, {"f0": self.WOFF2})
            assert resp.status_code == 200
            font = resp.get_json()["font"]
            assert font["id"] == "inter"

            pushed = [m for m in client.get_received()
                      if m["name"] == "controller_config_response"]
            assert pushed[-1]["args"][0]["config"]["frontend"]["custom_fonts"][0]["id"] == "inter"

            served = web.app.test_client().get(f"/fonts/inter/{font['faces'][0]['file']}")
            try:
                assert served.status_code == 200
                assert served.data == self.WOFF2
                assert served.mimetype == "font/woff2"
                assert "immutable" in served.headers["Cache-Control"]
            finally:
                served.close()

    def test_upload_rejects_invalid_font_with_message(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            web = self._web(tmpdir)
            resp = self._upload(web, {"name": "Inter", "faces": [{"field": "f0"}]},
                                {"f0": b"<html>nope</html>"})
            assert resp.status_code == 400
            assert "Not a font file" in resp.get_json()["error"]

    def test_upload_rejects_malformed_meta(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            web = self._web(tmpdir)
            resp = web.app.test_client().post(
                f"/api/fonts{_download_qs(web)}", data={"meta": "{not json"},
                content_type="multipart/form-data")
            assert resp.status_code == 400

    def test_serve_unknown_font_404s(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            web = self._web(tmpdir)
            resp = web.app.test_client().get("/fonts/inter/0123456789abcdef.woff2")
            assert resp.status_code == 404

    def test_delete_requires_login_then_removes(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            web = self._web(tmpdir)
            web.font_store.save({"name": "Inter", "faces": [{"field": "f0"}]},
                                {"f0": self.WOFF2})
            client = _connected_client(web)
            client.emit("delete_custom_font", {"id": "inter"})
            assert client.get_received()[0]["name"] == "custom_font_error"
            assert len(web.font_store.list()) == 1

            _login(web, client, tmpdir)
            client.emit("delete_custom_font", {"id": "inter"})
            assert web.font_store.list() == []

    def test_save_controller_config_never_persists_custom_fonts(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            web = self._web(tmpdir)
            client = _connected_client(web)
            _login(web, client, tmpdir)
            client.emit("save_controller_config", {"config": {"frontend": {
                "font_body": "inter", "custom_fonts": [{"id": "x"}]}}})
            web.facade.set_config.assert_called_once_with(
                {"frontend": {"font_body": "inter"}})


class TestAuthGatedHandlers:
    """Mutating handlers must no-op (and tell the client) without a prior
    successful 'login' on the same connection."""

    def test_save_controller_config_blocked_without_login(self):
        web, facade = _make_web_with_facade()
        client = _connected_client(web)

        client.emit("save_controller_config", {"config": {"a": 1}})

        facade.set_config.assert_not_called()
        assert client.get_received()[0]["name"] == "auth_required"

    def test_save_controller_config_allowed_after_login_strips_private_keys(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            web, facade = _make_web_with_facade()
            facade.get_config.return_value = {}
            client = _connected_client(web)
            _login(web, client, tmpdir)

            client.emit("save_controller_config", {
                "config": {"name": "hab1", "_internal": "should be dropped"}
            })

            facade.set_config.assert_called_once_with({"name": "hab1"})

    def test_save_controller_config_auto_syncs_export_when_share_changed(self):
        """The controller is the sole authority for the export destination, so
        a changed share config always pushes out to every connected module
        without a separate manual 'Sync to All Modules' click."""
        with tempfile.TemporaryDirectory() as tmpdir:
            web, facade = _make_web_with_facade()
            facade.get_config.side_effect = [
                {"export": {"share_ip": "10.0.0.1"}},
                {"export": {"share_ip": "10.0.0.2"}},
            ]
            facade.get_export_credentials.return_value = {"share_ip": "10.0.0.2"}
            facade.get_modules.return_value = {"cam1": {}, "cam2": {}}
            facade.sync_export_with_creds.return_value = {"success": True}
            client = _connected_client(web)
            _login(web, client, tmpdir)

            client.emit("save_controller_config", {
                "config": {"export": {"share_ip": "10.0.0.2"}}
            })

            assert facade.sync_export_with_creds.call_args_list == [
                call("cam1", {"share_ip": "10.0.0.2"}),
                call("cam2", {"share_ip": "10.0.0.2"}),
            ]

    def test_save_controller_config_no_sync_when_export_unchanged(self):
        """Saving an unrelated section (no share_ip/path/username/password
        change) should not re-push credentials to every module."""
        with tempfile.TemporaryDirectory() as tmpdir:
            web, facade = _make_web_with_facade()
            facade.get_config.side_effect = [
                {"export": {"share_ip": "10.0.0.1"}, "name": "old"},
                {"export": {"share_ip": "10.0.0.1"}, "name": "new"},
            ]
            client = _connected_client(web)
            _login(web, client, tmpdir)

            client.emit("save_controller_config", {
                "config": {"export": {"share_ip": "10.0.0.1"}, "name": "new"}
            })

            facade.sync_export_with_creds.assert_not_called()

    def test_save_controller_config_mounts_locally_on_export_change(self):
        """The controller's own file-browser mount (ensure_export_share_mounted)
        fires on any export-credential change, independent of the module push."""
        with tempfile.TemporaryDirectory() as tmpdir:
            web, facade = _make_web_with_facade()
            web.ensure_export_share_mounted = MagicMock(return_value=True)
            facade.get_config.side_effect = [
                {"export": {"share_ip": "10.0.0.1"}},
                {"export": {"share_ip": "10.0.0.2"}},
            ]
            client = _connected_client(web)
            _login(web, client, tmpdir)

            client.emit("save_controller_config", {
                "config": {"export": {"share_ip": "10.0.0.2"}}
            })

            web.ensure_export_share_mounted.assert_called_once()

    def test_start_recording_blocked_without_login(self):
        web, facade = _make_web_with_facade()
        client = _connected_client(web)

        client.emit("start_recording", {
            "target": "all", "session_name": "s1", "duration": None
        })

        facade.start_recording.assert_not_called()

    def test_start_recording_allowed_after_login(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            web, facade = _make_web_with_facade()
            client = _connected_client(web)
            _login(web, client, tmpdir)

            client.emit("start_recording", {
                "target": "all", "session_name": "s1", "duration": 30
            })

            facade.start_recording.assert_called_once_with("all", "s1", 30)

    def test_remove_module_blocked_without_login(self):
        web, facade = _make_web_with_facade()
        client = _connected_client(web)

        client.emit("remove_module", {"id": "cam1"})

        facade.remove_module.assert_not_called()

    def test_remove_module_allowed_after_login(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            web, facade = _make_web_with_facade()
            client = _connected_client(web)
            _login(web, client, tmpdir)

            client.emit("remove_module", {"id": "cam1"})

            facade.remove_module.assert_called_once_with("cam1")

    def test_get_controller_samba_info_blocked_without_login(self):
        """Carries a plaintext Samba password -- found missing _require_auth
        entirely while adding get_export_destination alongside it."""
        web, facade = _make_web_with_facade()
        client = _connected_client(web)

        client.emit("get_controller_samba_info")

        facade.get_controller_own_share_info.assert_not_called()
        assert client.get_received()[0]["name"] == "auth_required"

    def test_get_controller_samba_info_allowed_after_login(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            web, facade = _make_web_with_facade()
            facade.get_controller_own_share_info.return_value = {"share_ip": "10.0.0.1"}
            client = _connected_client(web)
            _login(web, client, tmpdir)

            client.emit("get_controller_samba_info")

            received = client.get_received()
            assert received[0]["name"] == "controller_samba_info_response"
            assert received[0]["args"][0] == {"share_ip": "10.0.0.1"}

    def test_get_export_destination_blocked_without_login(self):
        web, facade = _make_web_with_facade()
        client = _connected_client(web)

        client.emit("get_export_destination")

        facade.get_export_credentials.assert_not_called()
        assert client.get_received()[0]["name"] == "auth_required"

    def test_get_export_destination_uses_export_credentials_not_controller_preset(self):
        """The whole point of this handler existing separately from
        get_controller_samba_info -- must call get_export_credentials()
        (respects an external-NAS export.share_ip override), not
        get_controller_own_share_info() (always the controller's own
        address, "ignoring any NAS override" per its own docstring)."""
        with tempfile.TemporaryDirectory() as tmpdir:
            web, facade = _make_web_with_facade()
            facade.get_export_credentials.return_value = {"share_ip": "192.168.1.2", "share_path": "nas_share"}
            client = _connected_client(web)
            _login(web, client, tmpdir)

            client.emit("get_export_destination")

            received = client.get_received()
            assert received[0]["name"] == "export_destination_response"
            assert received[0]["args"][0] == {"share_ip": "192.168.1.2", "share_path": "nas_share"}
            facade.get_controller_own_share_info.assert_not_called()

    def test_update_pending_session_blocked_without_login(self):
        web, facade = _make_web_with_facade()
        client = _connected_client(web)

        client.emit("update_pending_session", {
            "session_name": "exp1", "new_session_name": "exp1_fixed", "duration_minutes": 30
        })

        facade.update_pending_session.assert_not_called()
        assert client.get_received()[0]["name"] == "session_error"

    def test_update_pending_session_allowed_after_login(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            web, facade = _make_web_with_facade()
            facade.update_pending_session.return_value = {
                "success": True, "session_name": "exp1_fixed"
            }
            client = _connected_client(web)
            _login(web, client, tmpdir)

            client.emit("update_pending_session", {
                "session_name": "exp1", "new_session_name": "exp1_fixed", "duration_minutes": 30
            })

            facade.update_pending_session.assert_called_once_with("exp1", "exp1_fixed", 30)
            received = client.get_received()
            assert received[-1]["name"] == "update_pending_session_result"
            assert received[-1]["args"][0] == {"success": True, "session_name": "exp1_fixed"}

    def test_update_pending_session_error_surfaces_session_error(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            web, facade = _make_web_with_facade()
            facade.update_pending_session.return_value = {
                "success": False, "error": "Session is not pending (state: active)"
            }
            client = _connected_client(web)
            _login(web, client, tmpdir)

            client.emit("update_pending_session", {
                "session_name": "exp1", "new_session_name": "exp1_fixed", "duration_minutes": 30
            })

            received = client.get_received()
            assert received[-1]["name"] == "session_error"
            assert received[-1]["args"][0] == {"error": "Session is not pending (state: active)"}

    def test_request_download_token_blocked_without_login(self):
        web, _ = _make_web_with_facade()
        client = _connected_client(web)

        client.emit("request_download_token")

        assert client.get_received()[0]["name"] == "auth_required"
        assert web._download_tokens == {}

    def test_request_download_token_allowed_after_login_and_is_valid(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            web, _ = _make_web_with_facade()
            client = _connected_client(web)
            _login(web, client, tmpdir)

            client.emit("request_download_token")

            received = client.get_received()
            assert received[-1]["name"] == "download_token"
            token = received[-1]["args"][0]["token"]
            assert web._check_download_token(token) is True

    def test_get_bug_report_blocked_without_login(self):
        web, _ = _make_web_with_facade()
        web._collect_bug_report = MagicMock()
        client = _connected_client(web)

        client.emit("get_bug_report")

        assert client.get_received()[0]["name"] == "auth_required"
        web._collect_bug_report.assert_not_called()

    def test_get_bug_report_allowed_after_login_passes_requester_sid(self):
        """The background thread must be handed the requesting connection's
        sid -- bug_report_status/bug_report_ready scope their emits to it
        (room=requester_sid) rather than broadcasting the diagnostics
        download link to every connected guest."""
        with tempfile.TemporaryDirectory() as tmpdir:
            web, _ = _make_web_with_facade()
            web._collect_bug_report = MagicMock()
            client = _connected_client(web)
            _login(web, client, tmpdir)

            client.emit("get_bug_report")

            web._collect_bug_report.assert_called_once()
            (called_sid,), _ = web._collect_bug_report.call_args
            assert called_sid  # a real sid was captured, not None/empty

    def test_clear_fault_blocked_without_login(self):
        web, facade = _make_web_with_facade()
        client = _connected_client(web)

        client.emit("clear_fault", {"session_name": "hab"})

        facade.clear_fault.assert_not_called()
        assert client.get_received()[0]["name"] == "session_error"

    def test_clear_fault_forwards_and_surfaces_errors(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            web, facade = _make_web_with_facade()
            facade.clear_fault.return_value = {"result": "success"}
            client = _connected_client(web)
            _login(web, client, tmpdir)

            client.emit("clear_fault", {"session_name": "hab"})
            facade.clear_fault.assert_called_once_with("hab")

            facade.clear_fault.return_value = {"result": "error", "error": "No fault to clear"}
            client.get_received()
            client.emit("clear_fault", {"session_name": "hab"})
            assert client.get_received()[-1]["name"] == "session_error"


class TestCheckReady:
    """validate_readiness makes each module mount+write+unmount against the
    shared export share (module.py's _check_export()) -- firing that at every
    module within the same instant is a thundering herd against the NAS's SMB
    server, confirmed live 2026-08-24 on a 20-module habitat deployment where
    most of the fleet failed readiness with a mix of I/O error / device busy /
    no-such-file even though the share itself was healthy throughout."""

    def test_readiness_dispatch_is_staggered_across_modules(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            web, facade = _make_web_with_facade()
            facade.get_modules_by_target.return_value = {
                "cam1": {}, "cam2": {}, "cam3": {},
            }
            facade.check_ptp_sync.return_value = {}
            client = _connected_client(web)
            _login(web, client, tmpdir)

            with patch.object(web.socketio, "sleep") as mock_sleep:
                client.emit("check_ready", {"target": "all"})

            # get_health is a cheap in-memory read -- fired at every module
            # immediately, no staggering needed.
            get_health_calls = [
                c for c in facade.send_command.call_args_list if c.args[1] == "get_health"
            ]
            assert len(get_health_calls) == 3

            # validate_readiness is the one that touches the shared export
            # share -- one call per module, with a stagger sleep before every
            # send after the first, plus the existing trailing 0.75s PTP wait.
            readiness_calls = [
                c for c in facade.send_command.call_args_list
                if c.args[1] == "validate_readiness"
            ]
            assert [c.args[0] for c in readiness_calls] == ["cam1", "cam2", "cam3"]
            assert mock_sleep.call_args_list == [call(0.3), call(0.3), call(0.75)]

    def test_single_module_target_has_no_stagger_delay(self):
        """Only one module -- nothing to stagger against, so the only sleep
        should be the existing trailing 0.75s PTP wait."""
        with tempfile.TemporaryDirectory() as tmpdir:
            web, facade = _make_web_with_facade()
            facade.get_modules_by_target.return_value = {"cam1": {}}
            facade.check_ptp_sync.return_value = {}
            client = _connected_client(web)
            _login(web, client, tmpdir)

            with patch.object(web.socketio, "sleep") as mock_sleep:
                client.emit("check_ready", {"target": "cam1"})

            assert mock_sleep.call_args_list == [call(0.75)]

    def test_explicit_module_list_wins_over_target(self):
        """A pending session's page checks its own modules (which can differ
        from its target): unknown ids are dropped and PTP is judged on
        exactly those modules."""
        with tempfile.TemporaryDirectory() as tmpdir:
            web, facade = _make_web_with_facade()
            facade.get_modules_by_target.return_value = {"cam1": {}, "cam2": {}, "mic1": {}}
            facade.check_ptp_sync.return_value = {}
            client = _connected_client(web)
            _login(web, client, tmpdir)

            with patch.object(web.socketio, "sleep"):
                client.emit("check_ready", {"modules": ["cam2", "gone"], "target": "all"})

            readiness = [c.args[0] for c in facade.send_command.call_args_list
                         if c.args[1] == "validate_readiness"]
            assert readiness == ["cam2"]
            facade.check_ptp_sync.assert_called_once_with("all", ["cam2"])


class TestSaveModuleConfig:
    """save_module_config: blocked while the target module is recording,
    and sent to the saved module only (FrameSync clients follow via
    reconcile_framesync)."""

    def test_blocked_while_module_is_recording(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            web, facade = _make_web_with_facade()
            facade.is_module_recording.return_value = True
            client = _connected_client(web)
            _login(web, client, tmpdir)

            client.emit("save_module_config", {
                "id": "camera_a", "config": {"camera": {"framesync_enabled": True}}
            })

            facade.set_target_module_config.assert_not_called()
            facade.send_command.assert_not_called()
            received = client.get_received()
            assert received[-1]["name"] == "module_config_error"
            assert received[-1]["args"][0]["module_id"] == "camera_a"

    def test_allowed_when_not_recording(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            web, facade = _make_web_with_facade()
            facade.is_module_recording.return_value = False
            facade.get_module_configs.return_value = {}
            client = _connected_client(web)
            _login(web, client, tmpdir)

            client.emit("save_module_config", {
                "id": "camera_a", "config": {"camera": {"framesync_enabled": True}}
            })

            facade.set_target_module_config.assert_called_once_with(
                "camera_a", {"camera": {"framesync_enabled": True}}
            )
            facade.send_command.assert_called_once_with(
                "camera_a", "set_config", {"camera": {"framesync_enabled": True}}
            )

    def test_saving_current_transmitter_goes_to_it_alone(self):
        """Clients follow a transmitter's fps/sensor_mode_index change via
        reconcile_framesync() after its echo, never straight from the save
        (that restarted both at once, 2026-10-23)."""
        with tempfile.TemporaryDirectory() as tmpdir:
            web, facade = _make_web_with_facade()
            facade.is_module_recording.return_value = False
            facade.get_module_configs.return_value = {
                "camera_a": {"true_config": {"camera": {"sync_mode": "server", "fps": 30}}},
                "camera_b": {"true_config": {"camera": {"sync_mode": "client", "fps": 30}}},
            }
            client = _connected_client(web)
            _login(web, client, tmpdir)

            client.emit("save_module_config", {
                "id": "camera_a", "config": {"camera": {"fps": 60, "sensor_mode_index": 3}}
            })

            assert [c.args[0] for c in facade.send_command.call_args_list] == ["camera_a"]

    def test_saving_a_non_transmitter_does_not_propagate(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            web, facade = _make_web_with_facade()
            facade.is_module_recording.return_value = False
            facade.get_module_configs.return_value = {
                "camera_a": {"true_config": {"camera": {"sync_mode": "client", "fps": 30}}},
                "camera_b": {"true_config": {"camera": {"sync_mode": "client", "fps": 30}}},
            }
            client = _connected_client(web)
            _login(web, client, tmpdir)

            client.emit("save_module_config", {
                "id": "camera_a", "config": {"camera": {"fps": 60}}
            })

            assert not any(c.args[0] == "camera_b" for c in facade.send_command.call_args_list)


class TestConfigChangeRecordingGuards:
    """reset_module_config and the fleet-wide apply_section_* handlers must
    reject a config change that would hit a module mid-recording -- the same
    protection save_module_config already applies per-module."""

    def test_reset_module_config_blocked_while_recording(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            web, facade = _make_web_with_facade()
            facade.is_module_recording.side_effect = lambda mid: mid == "camera_a"
            client = _connected_client(web)
            _login(web, client, tmpdir)

            client.emit("reset_module_config", {"module_id": "camera_a"})

            facade.send_command.assert_not_called()
            assert client.get_received()[-1]["name"] == "module_config_error"

    def test_reset_module_config_allowed_when_not_recording(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            web, facade = _make_web_with_facade()
            facade.is_module_recording.return_value = False
            client = _connected_client(web)
            _login(web, client, tmpdir)

            client.emit("reset_module_config", {"module_id": "camera_a"})

            facade.send_command.assert_called_once_with("camera_a", "reset_config", {})

    def test_apply_section_to_type_blocked_when_a_target_is_recording(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            web, facade = _make_web_with_facade()
            facade.get_modules.return_value = {
                "camera_a": {"type": "camera"}, "camera_b": {"type": "camera"},
            }
            facade.is_module_recording.side_effect = lambda mid: mid == "camera_b"
            client = _connected_client(web)
            _login(web, client, tmpdir)

            client.emit("apply_section_to_type", {
                "module_type": "camera", "section": "export",
                "data": {"max_bitrate_mb": 100},
            })

            facade.apply_section_to_type.assert_not_called()
            assert client.get_received()[-1]["name"] == "module_config_error"

    def test_apply_section_to_type_allowed_when_none_recording(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            web, facade = _make_web_with_facade()
            facade.get_modules.return_value = {
                "camera_a": {"type": "camera"}, "camera_b": {"type": "camera"},
            }
            facade.is_module_recording.return_value = False
            client = _connected_client(web)
            _login(web, client, tmpdir)

            client.emit("apply_section_to_type", {
                "module_type": "camera", "section": "export",
                "data": {"max_bitrate_mb": 100},
            })

            facade.apply_section_to_type.assert_called_once_with(
                "camera", "export", {"max_bitrate_mb": 100}
            )

    def test_apply_section_to_cameras_blocked_when_a_camera_is_recording(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            web, facade = _make_web_with_facade()
            facade.get_modules.return_value = {
                "camera_a": {"type": "camera"},
                "ttl_x": {"type": "ttl"},
            }
            facade.is_module_recording.side_effect = lambda mid: mid == "camera_a"
            client = _connected_client(web)
            _login(web, client, tmpdir)

            client.emit("apply_section_to_cameras", {
                "section": "camera", "data": {"rotation": 90},
            })

            facade.apply_section_to_cameras.assert_not_called()
            assert client.get_received()[-1]["name"] == "module_config_error"


class TestSendCommandDispatch:
    """The generic 'send_command' event -- routes to one module or broadcasts
    to every connected module when module_id == 'all'."""

    def test_blocked_without_login(self):
        web, facade = _make_web_with_facade()
        client = _connected_client(web)

        client.emit("send_command", {
            "type": "get_health", "module_id": "cam1", "params": {}
        })

        facade.send_command.assert_not_called()

    def test_broadcasts_to_every_module_when_target_is_all(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            web, facade = _make_web_with_facade()
            facade.get_modules.return_value = {"cam1": {}, "cam2": {}}
            client = _connected_client(web)
            _login(web, client, tmpdir)

            client.emit("send_command", {
                "type": "get_health", "module_id": "all", "params": {}
            })

            called_module_ids = {c.args[0] for c in facade.send_command.call_args_list}
            assert called_module_ids == {"cam1", "cam2"}

    def test_sends_to_single_module_only(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            web, facade = _make_web_with_facade()
            facade.get_modules.return_value = {"cam1": {}, "cam2": {}}
            client = _connected_client(web)
            _login(web, client, tmpdir)

            client.emit("send_command", {
                "type": "get_health", "module_id": "cam1", "params": {}
            })

            facade.send_command.assert_called_once_with("cam1", "get_health", {})

    def test_sync_pulses_are_refused_from_the_web_ui(self):
        """Buzzer pulses into a running session go through REST only."""
        with tempfile.TemporaryDirectory() as tmpdir:
            web, facade = _make_web_with_facade()
            client = _connected_client(web)
            _login(web, client, tmpdir)
            client.get_received()
            client.emit("send_command", {
                "type": "sync_pulses", "module_id": "microphone_4703", "params": {}})
            facade.send_command.assert_not_called()
            refused = [e for e in client.get_received() if e["name"] == "command_refused"]
            assert refused and refused[0]["args"][0]["command"] == "sync_pulses"

    def test_start_recording_command_appends_timestamp_to_experiment_name(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            web, facade = _make_web_with_facade()
            client = _connected_client(web)
            _login(web, client, tmpdir)

            client.emit("send_command", {
                "type": "start_recording", "module_id": "cam1",
                "params": {"experiment_name": "exp"},
            })

            _, _, params = facade.send_command.call_args[0]
            assert re.fullmatch(r"exp-\d{8}-\d{6}Z", params["experiment_name"])


class TestTtlEdgeStatus:
    """handle_module_status's 'ttl_edge' case -- a TTL module input-pin edge
    (ttl_module.py::_send_edge_status), fanned out to both the Socket.IO
    frontend and the /api/v1/events SSE stream so an edge is visible live,
    not just after the session exports."""

    def _status(self, **overrides):
        status = {
            "type": "ttl_edge", "pin": 4, "state": "LOW",
            "mode": "input", "description": "lever", "timestamp_ns": 123,
        }
        status.update(overrides)
        return status

    def test_emits_to_socketio(self):
        web, _ = _make_web_with_facade()
        client = _connected_client(web)

        web.handle_module_status("ttl_ab12", self._status())

        events = [e for e in client.get_received() if e["name"] == "ttl_edge"]
        assert len(events) == 1
        assert events[0]["args"][0] == {
            "module_id": "ttl_ab12", "pin": 4, "state": "LOW",
            "mode": "input", "description": "lever", "timestamp_ns": 123,
        }

    def test_published_to_sse_subscribers(self):
        web, _ = _make_web_with_facade()
        q = web._event_subscribe()

        web.handle_module_status("ttl_ab12", self._status(state="HIGH"))

        event = q.get_nowait()
        assert event["type"] == "ttl_edge"
        assert event["module_id"] == "ttl_ab12"
        assert event["state"] == "HIGH"

    def test_generator_pulse_status_types_are_unaffected(self):
        """Sanity check this case is additive -- an unrelated status type
        still falls through to handle_special_module_status untouched."""
        web, _ = _make_web_with_facade()
        client = _connected_client(web)

        web.handle_module_status("ttl_ab12", {"type": "something_else"})

        assert [e for e in client.get_received() if e["name"] == "ttl_edge"] == []


class TestLogin:
    def test_correct_password_authenticates_and_acks(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            web, _facade = _make_web_with_facade()
            web._ADMIN_CREDENTIALS_FILE = os.path.join(tmpdir, "admin_credentials")
            password = web._get_or_create_admin_password()
            client = _connected_client(web)

            client.emit("login", {"password": password})

            assert client.get_received()[0]["name"] == "login_success"

    def test_wrong_password_rejected(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            web, _facade = _make_web_with_facade()
            web._ADMIN_CREDENTIALS_FILE = os.path.join(tmpdir, "admin_credentials")
            web._get_or_create_admin_password()
            client = _connected_client(web)

            client.emit("login", {"password": "wrong"})

            assert client.get_received()[0]["name"] == "login_error"


class TestChangeAdminPassword:
    """Requires both an authenticated connection AND re-proof of the current
    password -- a session left logged in on a shared screen shouldn't be
    enough on its own to lock everyone else out."""

    def test_blocked_without_login(self):
        web, _facade = _make_web_with_facade()
        client = _connected_client(web)

        client.emit("change_admin_password", {
            "current_password": "x", "new_password": "newpassword123",
        })

        assert client.get_received()[0]["name"] == "change_password_error"

    def test_rejects_incorrect_current_password(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            web, _facade = _make_web_with_facade()
            client = _connected_client(web)
            _login(web, client, tmpdir)

            client.emit("change_admin_password", {
                "current_password": "wrong", "new_password": "newpassword123",
            })

            received = client.get_received()
            assert received[0]["name"] == "change_password_error"
            assert "incorrect" in received[0]["args"][0]["error"]

    def test_rejects_short_new_password(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            web, _facade = _make_web_with_facade()
            client = _connected_client(web)
            current = _login(web, client, tmpdir)

            client.emit("change_admin_password", {
                "current_password": current, "new_password": "short",
            })

            received = client.get_received()
            assert received[0]["name"] == "change_password_error"
            assert "8 characters" in received[0]["args"][0]["error"]

    def test_success_persists_new_password(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            web, _facade = _make_web_with_facade()
            client = _connected_client(web)
            current = _login(web, client, tmpdir)

            client.emit("change_admin_password", {
                "current_password": current, "new_password": "brandnewpw",
            })

            received = client.get_received()
            assert received[0]["name"] == "change_password_success"
            assert web._check_admin_password("brandnewpw") is True
            assert web._check_admin_password(current) is False


# ---------------------------------------------------------------------------
# Tier 4: system-mutating code -- subprocess/threading mocked, nothing real
# ever runs. These assert "the right command was built and issued", not
# real mount/reboot/deploy behaviour, which can't be unit-tested without
# actual hardware.
# ---------------------------------------------------------------------------

class TestCheckNasFreeSpace:
    def test_no_share_ip_configured_skips_check_entirely(self):
        """No mocking needed -- an unconfigured NAS returns None before
        touching subprocess or the filesystem at all."""
        web, _facade = _make_web_with_facade()
        assert web._check_nas_free_space() is None

    def test_mount_permission_denied_returns_friendly_error(self):
        web, _facade = _make_web_with_facade(**{
            "export.share_ip": "10.0.0.50",
            "export.share_path": "controller_share",
            "export.share_username": "pi",
            "export.share_password": "wrongpw",
        })
        mount_result = MagicMock(
            returncode=1, stderr="mount error(13): Permission denied"
        )

        with patch("src.controller.web.subprocess.run", return_value=mount_result), \
             patch("src.controller.web.Path.mkdir"), \
             patch("src.controller.web.Path.is_mount", return_value=False):
            error = web._check_nas_free_space()

        assert error is not None
        assert "rejected the credentials" in error


class TestEnsureExportShareMounted:
    """Keeps export.mount_path in sync with wherever export.share_ip
    currently points, so the session-detail file browser/downloads see the
    same files modules exported to a remote NAS rather than an empty local
    directory. subprocess/Path mocked throughout -- these assert the right
    commands are built, not real mount behaviour."""

    @staticmethod
    def _run_side_effect(own_ip, mount_returncode=0, mount_stderr=""):
        def _run(cmd, **kwargs):
            if cmd[0] == "nmcli":
                return MagicMock(returncode=0, stdout=f"{own_ip}/24\n")
            if cmd[:2] == ["sudo", "umount"]:
                return MagicMock(returncode=0, stderr="")
            if cmd[:2] == ["sudo", "mount"]:
                return MagicMock(returncode=mount_returncode, stderr=mount_stderr)
            raise AssertionError(f"unexpected subprocess call: {cmd}")
        return _run

    def test_no_share_ip_configured_unmounts_stale_mount_and_returns_true(self):
        """A previous session may have left an external-NAS mount in place;
        clearing export.share_ip back to 'use the controller itself' must
        unmount it so export.mount_path reverts to the plain local
        directory backing the controller's own Samba share."""
        web, _facade = _make_web_with_facade()
        run = MagicMock(side_effect=self._run_side_effect(own_ip="10.0.0.1"))

        with patch("src.controller.web.subprocess.run", run), \
             patch("src.controller.web.Path.is_mount", return_value=True), \
             patch("src.controller.web.Path.mkdir"):
            assert web.ensure_export_share_mounted() is True

        prefixes = [c.args[0][:2] for c in run.call_args_list]
        assert prefixes.count(["sudo", "umount"]) == 1
        assert not any(c.args[0][:2] == ["sudo", "mount"] for c in run.call_args_list)

    def test_share_ip_matching_own_address_treated_as_local(self):
        """export.share_ip happening to equal the controller's own address
        must never CIFS-mount the controller's own share directory onto
        itself -- that would break the controller's own Samba server, not
        just be redundant."""
        web, _facade = _make_web_with_facade(**{"export.share_ip": "10.0.0.1"})
        run = MagicMock(side_effect=self._run_side_effect(own_ip="10.0.0.1"))

        with patch("src.controller.web.subprocess.run", run), \
             patch("src.controller.web.Path.is_mount", return_value=False), \
             patch("src.controller.web.Path.mkdir"):
            assert web.ensure_export_share_mounted() is True

        assert not any(c.args[0][:2] == ["sudo", "mount"] for c in run.call_args_list)

    def test_remote_share_mounts_with_configured_credentials(self):
        web, _facade = _make_web_with_facade(**{
            "export.share_ip":       "192.168.1.2",
            "export.share_path":     "habitat_recording",
            "export.share_username": "saviour_module",
            "export.share_password": "hunter2",
            "export.mount_path":     "/home/pi/controller_share",
        })
        run = MagicMock(side_effect=self._run_side_effect(own_ip="10.0.0.1"))

        with patch("src.controller.web.subprocess.run", run), \
             patch("src.controller.web.Path.is_mount", return_value=False), \
             patch("src.controller.web.Path.mkdir"):
            assert web.ensure_export_share_mounted() is True

        mount_calls = [
            c.args[0] for c in run.call_args_list if c.args[0][:2] == ["sudo", "mount"]
        ]
        assert len(mount_calls) == 1
        cmd = mount_calls[0]
        assert cmd[4] == "//192.168.1.2/habitat_recording"
        assert cmd[5] == "/home/pi/controller_share"
        # The password must never be on the command line (sudo logs it to the
        # journal) -- it goes in a 0600 credentials file instead.
        assert "hunter2" not in " ".join(cmd)
        creds = [o for o in cmd[7].split(",") if o.startswith("credentials=")]
        assert len(creds) == 1
        with open(creds[0].split("=", 1)[1]) as f:
            assert f.read() == "username=saviour_module\npassword=hunter2\n"

    def test_mount_failure_returns_false_without_raising(self):
        web, _facade = _make_web_with_facade(**{"export.share_ip": "192.168.1.2"})
        run = MagicMock(side_effect=self._run_side_effect(
            own_ip="10.0.0.1", mount_returncode=1,
            mount_stderr="mount error(13): Permission denied",
        ))

        with patch("src.controller.web.subprocess.run", run), \
             patch("src.controller.web.Path.is_mount", return_value=False), \
             patch("src.controller.web.Path.mkdir"):
            assert web.ensure_export_share_mounted() is False


class TestUpdateDeployHandlersAuthGate:
    """The whole update/deploy family (deploy_update, deploy_update_to_controller,
    stage_current_version, git_pull_update, upload_update_start/chunk) must reject
    an unauthenticated connection via the generic "auth_required" event, same as
    every other mutating handler -- see TestAuthGatedHandlers. These previously
    emitted handler-specific event names (deploy_update_error/upload_update_error)
    that AuthGate.jsx's generic re-login listener doesn't recognise, so a lapsed
    session (e.g. after a backend restart) looked like a silent, unrecoverable
    failure instead of reopening the login form."""

    def test_deploy_update_blocked_without_login(self):
        # Note: get_modules() is already called once by the "connect" handler
        # (broadcasts the initial module list), so only the *emitted event*
        # -- not call counts -- distinguishes a blocked vs. a processed command.
        web, _facade = _make_web_with_facade()
        client = _connected_client(web)
        client.get_received()  # drain the connect-time modules_update

        client.emit("deploy_update")

        assert client.get_received()[0]["name"] == "auth_required"

    def test_deploy_update_to_controller_blocked_without_login(self):
        web, _facade = _make_web_with_facade()
        client = _connected_client(web)

        with patch("src.controller.web.os.path.exists") as exists:
            client.emit("deploy_update_to_controller")
            exists.assert_not_called()

        assert client.get_received()[0]["name"] == "auth_required"

    def test_stage_current_version_blocked_without_login(self):
        web, _facade = _make_web_with_facade()
        client = _connected_client(web)

        client.emit("stage_current_version")

        assert client.get_received()[0]["name"] == "auth_required"

    def test_git_pull_update_blocked_without_login(self):
        web, _facade = _make_web_with_facade()
        client = _connected_client(web)

        client.emit("git_pull_update")

        assert client.get_received()[0]["name"] == "auth_required"

    def test_upload_update_start_blocked_without_login(self):
        web, _facade = _make_web_with_facade()
        client = _connected_client(web)

        client.emit("upload_update_start", {"filename": "x.zip"})

        assert client.get_received()[0]["name"] == "auth_required"

    def test_upload_update_chunk_blocked_without_login(self):
        web, _facade = _make_web_with_facade()
        client = _connected_client(web)

        client.emit("upload_update_chunk", {"index": 0, "data": b""})

        assert client.get_received()[0]["name"] == "auth_required"


class _InlineThread:
    """threading.Thread stand-in that runs the target on start()."""

    def __init__(self, target=None, daemon=None, name=None, **_kw):
        self._target = target

    def start(self):
        self._target()


class TestGitPullUpdate:
    """The Socket.IO git-pull handler drives system_update's primitives and
    reports each stage; it never runs git itself."""

    def _run(self, su_mock, data=None):
        with tempfile.TemporaryDirectory() as tmpdir:
            web, _facade = _make_web_with_facade()
            client = _connected_client(web)
            _login(web, client, tmpdir)
            with patch("src.controller.web.threading.Thread", _InlineThread):
                client.emit("git_pull_update", data or {})
            return [m["name"] for m in client.get_received()], client

    def _su(self):
        su_mock = MagicMock()
        su_mock.git_checkout_info.return_value = {
            "available": True, "branch": "staging", "remote": "git@x:y.git"}
        su_mock.reset_to_origin.return_value = "abc1234"
        su_mock.stage_zip.return_value = {"version": "v1"}
        su_mock.snapshot.return_value = {"ok": True}
        return su_mock

    def test_stage_only_fetches_snapshots_resets_stages(self):
        su_mock = self._su()
        order = MagicMock()
        for name in ("fetch", "snapshot", "reset_to_origin", "stage_zip"):
            order.attach_mock(getattr(su_mock, name), name)
        with patch("src.controller.web.su", su_mock):
            names, _ = self._run(su_mock)

        assert [c[0] for c in order.mock_calls] == [
            "fetch", "snapshot", "reset_to_origin", "stage_zip"]
        su_mock.fetch.assert_called_once_with("staging", su_mock.SRC_ROOT)
        su_mock.build_and_restart.assert_not_called()
        assert names.count("git_pull_status") == 3
        assert "upload_update_complete" in names

    def test_apply_controller_builds_and_restarts(self):
        su_mock = self._su()
        with patch("src.controller.web.su", su_mock):
            self._run(su_mock, {"apply_controller": True})
        su_mock.build_and_restart.assert_called_once()

    def test_git_failure_reports_error(self):
        import subprocess as sp
        su_mock = self._su()
        su_mock.fetch.side_effect = sp.CalledProcessError(
            128, "git", stderr="Permission denied (publickey)")
        with patch("src.controller.web.su", su_mock):
            names, _ = self._run(su_mock)
        assert "upload_update_error" in names
        su_mock.reset_to_origin.assert_not_called()
        su_mock.stage_zip.assert_not_called()

    def test_unavailable_checkout_reports_reason(self):
        su_mock = self._su()
        su_mock.git_checkout_info.return_value = {
            "available": False, "reason": "No git checkout on this device"}
        with patch("src.controller.web.su", su_mock):
            names, _ = self._run(su_mock)
        assert names == ["upload_update_error"]
        su_mock.fetch.assert_not_called()


class TestDeployUpdateToModule:
    """Forwards an 'update_saviour' command to one module -- doesn't touch
    subprocess itself, just os.path.exists() on the staged package."""

    def test_blocked_without_login(self):
        web, facade = _make_web_with_facade()
        client = _connected_client(web)

        client.emit("deploy_update_to_module", {"module_id": "cam1"})

        facade.send_command.assert_not_called()
        # Must use the generic "auth_required" event -- it's the only one
        # AuthGate.jsx listens for to reopen the login modal. A stray
        # handler-specific event name here leaves the user stuck looking
        # logged-in with no way to actually re-authenticate.
        assert client.get_received()[0]["name"] == "auth_required"

    def test_missing_module_id_emits_error(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            web, _facade = _make_web_with_facade()
            client = _connected_client(web)
            _login(web, client, tmpdir)

            client.emit("deploy_update_to_module", {})

            received = client.get_received()
            assert received[0]["name"] == "deploy_update_error"
            assert "module_id" in received[0]["args"][0]["error"]

    def test_no_update_staged_emits_error(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            web, _facade = _make_web_with_facade()
            client = _connected_client(web)
            _login(web, client, tmpdir)

            with patch("src.controller.web.os.path.exists", return_value=False):
                client.emit("deploy_update_to_module", {"module_id": "cam1"})

            received = client.get_received()
            assert received[0]["name"] == "deploy_update_error"
            assert "No update staged" in received[0]["args"][0]["error"]

    def test_success_forwards_command_with_controller_url(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            web, facade = _make_web_with_facade()
            facade.controller.network.ip = "10.0.0.5"
            client = _connected_client(web)
            _login(web, client, tmpdir)

            with patch("src.controller.web.os.path.exists", return_value=True):
                client.emit("deploy_update_to_module", {"module_id": "cam1"})

            facade.send_command.assert_called_once_with(
                "cam1", "update_saviour", {"controller_url": "http://10.0.0.5:5000"}
            )


class TestDestructiveSystemActions:
    """shutdown/reboot handlers ack immediately, then do the actual
    subprocess.Popen call from a background thread after a short delay. We
    capture that thread's target and invoke it ourselves (with Popen and
    time.sleep mocked) instead of really spawning a thread and waiting --
    verifies the right command gets built without ever risking a real
    shutdown/reboot in the test run."""

    def test_shutdown_saviour_blocked_without_login(self):
        web, facade = _make_web_with_facade()
        client = _connected_client(web)

        client.emit("shutdown_saviour")

        facade.send_command.assert_not_called()

    def test_shutdown_saviour_notifies_modules_then_powers_off(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            web, facade = _make_web_with_facade()
            facade.get_modules.return_value = {"cam1": {"ip": "10.0.0.2"}, "cam2": {}}
            client = _connected_client(web)
            _login(web, client, tmpdir)

            with patch.object(web.socketio, "start_background_task") as bg, \
                 patch("src.controller.web.subprocess.Popen") as mock_popen, \
                 patch.object(web.socketio, "sleep"), \
                 patch("src.controller.web.shutdown_wait.wait_for_modules_down",
                       return_value={"cam1": True, "cam2": True}) as wait:
                client.emit("shutdown_saviour")

                sent_ids = {c.args[0] for c in facade.send_command.call_args_list}
                assert sent_ids == {"cam1", "cam2"}
                assert all(
                    c.args[1] == "shutdown" for c in facade.send_command.call_args_list
                )
                ack = client.get_received()[0]
                assert ack["name"] == "shutdown_saviour_ack"
                assert [m["id"] for m in ack["args"][0]["modules"]] == ["cam1", "cam2"]

                bg.call_args.args[0]()
                assert wait.call_args.args[0][0]["ip"] == "10.0.0.2"
                names = [m["name"] for m in client.get_received()]
                assert "shutdown_saviour_controller" in names
                mock_popen.assert_called_once_with(["sudo", "shutdown", "now"])

    def test_reboot_controller_acks_then_reboots(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            web, _facade = _make_web_with_facade()
            client = _connected_client(web)
            _login(web, client, tmpdir)

            with patch("src.controller.web.threading.Thread") as mock_thread, \
                 patch("src.controller.web.subprocess.Popen") as mock_popen, \
                 patch("src.controller.web.time.sleep"):
                client.emit("reboot_controller")

                received = client.get_received()
                assert received[0]["name"] == "controller_action_ack"
                assert received[0]["args"][0]["action"] == "reboot"

                target = mock_thread.call_args.kwargs["target"]
                target()
                mock_popen.assert_called_once_with(["sudo", "reboot"])


class TestSetControllerTime:
    """Wraps `timedatectl set-time`, temporarily disabling NTP sync first if
    it's active -- neither of which can run in this test, so subprocess.run
    is mocked to hand back canned NTP-disabled / success-or-failure results."""

    def test_success_calls_set_time_with_formatted_timestamp(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            web, _facade = _make_web_with_facade()
            client = _connected_client(web)
            _login(web, client, tmpdir)

            show_result = MagicMock(stdout="NTP=no\n")
            set_time_result = MagicMock(returncode=0)
            with patch("src.controller.web.subprocess.run",
                       side_effect=[show_result, set_time_result]) as mock_run:
                client.emit("set_controller_time", {"iso": "2026-08-03T12:00:00Z"})

            received = client.get_received()
            assert received[0]["name"] == "set_time_result"
            assert received[0]["args"][0]["success"] is True
            assert mock_run.call_args_list[1].args[0] == [
                "timedatectl", "set-time", "2026-08-03 12:00:00"
            ]

    def test_failure_reports_stderr_in_error(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            web, _facade = _make_web_with_facade()
            client = _connected_client(web)
            _login(web, client, tmpdir)

            show_result = MagicMock(stdout="NTP=no\n")
            set_time_result = MagicMock(
                returncode=1, stderr="Failed to set time", stdout=""
            )
            with patch("src.controller.web.subprocess.run",
                       side_effect=[show_result, set_time_result]):
                client.emit("set_controller_time", {"iso": "2026-08-03T12:00:00Z"})

            received = client.get_received()
            assert received[0]["name"] == "set_time_result"
            assert received[0]["args"][0]["success"] is False
            assert "Failed to set time" in received[0]["args"][0]["error"]


class TestTeamsWebhookTest:
    """test_teams_webhook: auth-gated, runs notifier.send_test in a thread,
    and forwards the operator's typed (possibly unsaved) webhook_url."""

    def test_blocked_without_login(self):
        web, facade = _make_web_with_facade()
        client = _connected_client(web)
        client.emit("test_teams_webhook", {"webhook_url": "https://x.invalid/h"})
        facade.controller.notifier.send_test.assert_not_called()

    def test_forwards_typed_webhook_url_to_send_test(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            web, facade = _make_web_with_facade()
            facade.controller.notifier.send_test.return_value = (True, "Message delivered (HTTP 200)")
            client = _connected_client(web)
            _login(web, client, tmpdir)

            with patch("src.controller.web.threading.Thread") as mock_thread:
                client.emit("test_teams_webhook", {"webhook_url": "https://typed.invalid/h"})
                target = mock_thread.call_args.kwargs["target"]
                target()

            facade.controller.notifier.send_test.assert_called_once_with(
                webhook_url="https://typed.invalid/h"
            )
            assert client.get_received()[-1]["name"] == "teams_test_result"

    def test_no_payload_passes_none_override(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            web, facade = _make_web_with_facade()
            facade.controller.notifier.send_test.return_value = (False, "no webhook")
            client = _connected_client(web)
            _login(web, client, tmpdir)

            with patch("src.controller.web.threading.Thread") as mock_thread:
                client.emit("test_teams_webhook")
                mock_thread.call_args.kwargs["target"]()

            facade.controller.notifier.send_test.assert_called_once_with(webhook_url=None)


# ---------------------------------------------------------------------------
# Storage page: NAS probe / history / overview
# ---------------------------------------------------------------------------

class TestProbeNas:
    def test_no_share_ip_measures_the_controller_share(self, tmp_path):
        web = _make_web(**{"export.share_ip": "", "export.mount_path": str(tmp_path)})
        probe = web._probe_nas()
        assert probe["kind"] == "local" and probe["path"] == str(tmp_path)
        assert probe["configured"] is True and probe["reachable"] is True
        assert probe["free_bytes"] > 0 and probe["total_bytes"] >= probe["free_bytes"]
        assert probe["writable"] is True
        assert not list(tmp_path.iterdir())          # the probe file is removed

    def test_missing_controller_share_reported_not_blocking(self, tmp_path):
        web = _make_web(**{"export.share_ip": "",
                           "export.mount_path": str(tmp_path / "nope")})
        probe = web._probe_nas()
        assert probe["reachable"] is False and "not found" in probe["error"]
        assert web._check_nas_free_space(probe) is None

    def test_low_controller_share_blocks_with_its_own_wording(self):
        web = _make_web(**{"recording.nas_min_free_pct": 5})
        probe = {"configured": True, "reachable": True, "writable": True,
                 "free_bytes": 4, "total_bytes": 100, "error": None, "kind": "local"}
        assert web._check_nas_free_space(probe).startswith("Controller share has only")

    def test_check_free_space_reuses_passed_probe(self):
        web = _make_web(**{"recording.nas_min_free_pct": 5})
        # 4% free -> below the 5% gate -> the familiar preflight string
        probe = {"configured": True, "reachable": True, "writable": True,
                 "free_bytes": 4, "total_bytes": 100, "error": None}
        msg = web._check_nas_free_space(probe)
        assert msg is not None and "4.0% free" in msg and "at least 5%" in msg

    def test_check_free_space_ok_returns_none(self):
        web = _make_web(**{"recording.nas_min_free_pct": 5})
        probe = {"configured": True, "reachable": True, "writable": True,
                 "free_bytes": 50, "total_bytes": 100, "error": None}
        assert web._check_nas_free_space(probe) is None

    def test_check_free_space_unreachable_returns_probe_error(self):
        web = _make_web()
        probe = {"configured": True, "reachable": False, "writable": None,
                 "free_bytes": None, "total_bytes": None, "error": "Cannot reach NAS"}
        assert web._check_nas_free_space(probe) == "Cannot reach NAS"


class TestNasHealthCheck:
    def _web(self, **cfg):
        web, facade = _make_web_with_facade(**cfg)
        facade.get_recording_sessions.return_value = {}
        facade.get_module_health.return_value = {}
        facade.get_modules.return_value = {}
        return web

    def test_records_history_and_enriches_health(self):
        web = self._web(**{"export.share_ip": "10.0.0.1",
                           "recording.nas_min_free_pct": 5,
                           "recording.nas_warn_free_pct": 15})
        probe = {"configured": True, "reachable": True, "writable": True,
                 "free_bytes": 30 * 1_073_741_824, "total_bytes": 100 * 1_073_741_824,
                 "error": None}
        with patch.object(web, "_probe_nas", return_value=probe):
            web._run_nas_health_check()
        assert web._nas_health["status"] == "ok"
        assert web._nas_health["free_gb"] == 30.0
        assert web._nas_health["free_pct"] == 30.0
        assert len(web._nas_history) == 1
        assert web._nas_history[0][1] == 30 * 1_073_741_824

    def test_warn_status_between_warn_and_min(self):
        web = self._web(**{"export.share_ip": "10.0.0.1",
                           "recording.nas_min_free_pct": 5,
                           "recording.nas_warn_free_pct": 15})
        probe = {"configured": True, "reachable": True, "writable": True,
                 "free_bytes": 10, "total_bytes": 100, "error": None}
        with patch.object(web, "_probe_nas", return_value=probe):
            web._run_nas_health_check()
        assert web._nas_health["status"] == "warn"

    def test_error_status_below_min(self):
        web = self._web(**{"export.share_ip": "10.0.0.1",
                           "recording.nas_min_free_pct": 5})
        probe = {"configured": True, "reachable": True, "writable": True,
                 "free_bytes": 2, "total_bytes": 100, "error": None}
        with patch.object(web, "_probe_nas", return_value=probe):
            web._run_nas_health_check()
        assert web._nas_health["status"] == "error"

    def test_histories_survive_a_restart(self, tmp_path):
        hist = tmp_path / "storage_history.json"
        web = self._web(**{"export.share_ip": "10.0.0.1"})
        probe = {"configured": True, "reachable": True, "writable": True,
                 "free_bytes": 30, "total_bytes": 100, "error": None}
        with patch.object(type(web), "_STORAGE_HISTORY_FILE", str(hist)), \
             patch.object(web, "_probe_nas", return_value=probe):
            web._run_nas_health_check()
            assert hist.exists()
            web2 = self._web(**{"export.share_ip": "10.0.0.1"})
        assert [s[1:] for s in web2._nas_history] == [(30, 100)]
        assert len(web2._data_rate_history) == 1

    def test_prune_drops_samples_past_retention(self):
        web = self._web()
        now = 1_000_000_000.0
        old = now - web._NAS_HISTORY_RETENTION_S - 10
        web._nas_history.extend([(old, 1, 2), (now, 3, 4)])
        with patch("src.controller.web.time.time", return_value=now):
            web._prune_nas_history()
        assert list(web._nas_history) == [(now, 3, 4)]


class TestStorageOverview:
    def test_aggregates_backlog_and_disks(self):
        web, facade = _make_web_with_facade()
        s1 = RecordingSession(session_name="s1", target="camera")
        s1.pending_exports = 2
        s1.total_exports_failed = 1
        s1.total_exports_complete = 10
        s2 = RecordingSession(session_name="s2", target="camera")  # nothing pending
        facade.get_recording_sessions.return_value = {"s1": s1, "s2": s2}
        facade.get_module_health.return_value = {
            "cam_a": {"disk_space": 90.0, "disk_used_gb": 90.0, "disk_total_gb": 100.0},
            "cam_b": {"disk_space": 10.0, "disk_used_gb": 10.0, "disk_total_gb": 100.0},
        }
        facade.get_modules.return_value = {"cam_a": {"name": "A", "type": "camera"}}

        ov = web._storage_overview()
        assert ov["exports"]["pending"] == 2
        assert ov["exports"]["failed"] == 1
        assert [s["session_name"] for s in ov["exports"]["sessions"]] == ["s1"]
        # disks sorted fullest-first
        assert [d["module_id"] for d in ov["disks"]] == ["cam_a", "cam_b"]
        assert ov["disks"][0]["name"] == "A"
        assert ov["disks"][0]["free_gb"] == 10.0
        assert ov["disks"][1]["name"] == "cam_b"  # falls back to id

    def test_fill_forecast_from_nas_history(self):
        web, facade = _make_web_with_facade()
        facade.get_recording_sessions.return_value = {}
        facade.get_module_health.return_value = {}
        now = 1_800_000_000.0
        gib = 1024 ** 3
        # 2 days of 5-min samples, 10 GB/day, 1000 of 2000 GB free now
        web._nas_history = deque(
            (now - i * 300, int(1000 * gib + i * 300 * 10 * gib / 86400), 2000 * gib)
            for i in range(576, -1, -1))
        web._nas_health = {"free_gb": 1000.0, "min_free_pct": 5}
        with patch("src.controller.web.time.time", return_value=now):
            f = web._storage_overview()["fill_forecast"]
        assert f["state"] == "filling"
        assert f["gb_per_day"] == pytest.approx(10, rel=1e-2)
        assert f["days_to_full"] == pytest.approx(100, abs=0.5)
        assert f["days_to_min"] == pytest.approx(90, abs=0.5)

    def test_survives_facade_errors(self):
        web, facade = _make_web_with_facade()
        facade.get_recording_sessions.side_effect = RuntimeError("boom")
        facade.get_module_health.side_effect = RuntimeError("boom")
        facade.get_module_configs.side_effect = RuntimeError("boom")
        ov = web._storage_overview()
        assert ov["exports"]["pending"] == 0
        assert ov["disks"] == []
        assert ov["data_rate"]["recording_mb_per_min"] == 0
        assert ov["data_rate"]["fleet_est_mb_per_min"] == 0
        assert ov["data_rate"]["fleet_est_module_count"] == 0

    def test_data_rate_estimate_and_local_buffer(self):
        web, facade = _make_web_with_facade()
        facade.get_recording_sessions.return_value = {}
        facade.get_module_health.return_value = {
            "cam_a": {"disk_space": 20.0, "disk_used_gb": 20.0,
                      "disk_total_gb": 100.0, "recording": True},
        }
        facade.get_modules.return_value = {"cam_a": {"name": "A", "type": "loom_camera"}}
        facade.get_module_configs.return_value = {
            "cam_a": {"true_config": {"camera": {"bitrate_mb": 2, "fps": 30}}}
        }
        web._nas_health = {"free_gb": 500.0}

        ov = web._storage_overview()
        d = ov["disks"][0]
        # 2 Mbit + 30fps CSV ~= 15.2 MB/min
        assert 15.0 <= d["est_mb_per_min"] <= 15.5
        # 80 GB free / 15.2 MB/min ~= 5390 min
        assert d["local_buffer_min"] > 5000
        assert d["recording"] is True
        assert ov["data_rate"]["recording_module_count"] == 1
        assert 15.0 <= ov["data_rate"]["recording_mb_per_min"] <= 15.5
        assert ov["data_rate"]["share_runway_hours"] is not None
        # Expected-flat-out aggregate is populated regardless of recording state.
        assert 15.0 <= ov["data_rate"]["fleet_est_mb_per_min"] <= 15.5
        assert ov["data_rate"]["fleet_est_module_count"] == 1
        assert ov["data_rate"]["est_share_runway_hours"] is not None

    def test_fleet_estimate_populated_with_nothing_recording(self):
        web, facade = _make_web_with_facade()
        facade.get_recording_sessions.return_value = {}
        facade.get_module_health.return_value = {
            "cam_a": {"disk_space": 20.0, "disk_used_gb": 20.0,
                      "disk_total_gb": 100.0},  # note: no "recording" key
            "cam_b": {"disk_space": 20.0, "disk_used_gb": 20.0,
                      "disk_total_gb": 100.0},
        }
        facade.get_modules.return_value = {
            "cam_a": {"name": "A", "type": "loom_camera"},
            "cam_b": {"name": "B", "type": "loom_camera"},
        }
        facade.get_module_configs.return_value = {
            "cam_a": {"true_config": {"camera": {"bitrate_mb": 2, "fps": 30}}},
            "cam_b": {"true_config": {"camera": {"bitrate_mb": 2, "fps": 30}}},
        }
        web._nas_health = {"free_gb": 500.0}

        dr = web._storage_overview()["data_rate"]
        assert dr["recording_module_count"] == 0
        assert dr["recording_mb_per_min"] == 0
        # Two cameras at ~15.2 MB/min each.
        assert 30.0 <= dr["fleet_est_mb_per_min"] <= 30.6
        assert dr["fleet_est_module_count"] == 2
        assert dr["est_share_runway_hours"] is not None

    def test_data_rate_none_for_unknown_module_type(self):
        web, facade = _make_web_with_facade()
        facade.get_recording_sessions.return_value = {}
        facade.get_module_health.return_value = {
            "x": {"disk_space": 10.0, "disk_used_gb": 1.0, "disk_total_gb": 10.0},
        }
        facade.get_modules.return_value = {"x": {"name": "X", "type": "weather"}}
        facade.get_module_configs.return_value = {}
        ov = web._storage_overview()
        assert ov["disks"][0]["est_mb_per_min"] is None
        assert ov["disks"][0]["local_buffer_min"] is None


class TestEstimateDataRate:
    def test_sums_target_modules_using_target_config(self):
        web, facade = _make_web_with_facade()
        facade.get_modules_by_target.return_value = {
            "cam_a": {"name": "A", "type": "camera"},
            "mic_a": {"name": "M", "type": "microphone"},
        }
        facade.get_module_configs.return_value = {
            "cam_a": {"target_config": {"camera": {"bitrate_mb": 2, "fps": 30}}},
            "mic_a": {"target_config": {"audiomoth": {"sample_rate": 192000},
                                       "audiomoth_labels": {"a": 1, "b": 2}}},
        }
        web._nas_health = {"free_gb": 100.0}

        est = web._estimate_data_rate("all")
        # camera ~15.2 + mic 2x192k*2 = 46.08 -> ~61.3 MB/min
        assert 60.0 <= est["total_mb_per_min"] <= 62.0
        assert est["total_gb_per_hour"] > 3
        assert est["share_runway_hours"] is not None
        assert {m["module_id"] for m in est["modules"]} == {"cam_a", "mic_a"}

    def test_no_share_free_gb_means_no_runway(self):
        web, facade = _make_web_with_facade()
        facade.get_modules_by_target.return_value = {
            "cam_a": {"name": "A", "type": "camera"}}
        facade.get_module_configs.return_value = {}
        facade.get_module_health.return_value = {}
        web._nas_health = {}
        est = web._estimate_data_rate("camera")
        assert est["share_runway_hours"] is None
        assert est["supported_minutes"] is None
        assert est["total_mb_per_min"] > 0

    def test_supported_minutes_is_min_of_share_and_local_buffer(self):
        web, facade = _make_web_with_facade()
        facade.get_modules_by_target.return_value = {
            "cam_a": {"name": "A", "type": "camera"},
        }
        facade.get_module_configs.return_value = {
            "cam_a": {"target_config": {"camera": {"bitrate_mb": 2, "fps": 30}}},
        }
        # 2 GB free local; camera ~15.2 MB/min -> local buffer ~135 min.
        facade.get_module_health.return_value = {
            "cam_a": {"disk_used_gb": 98.0, "disk_total_gb": 100.0},
        }
        # huge share -> share runway is hours, local disk is the constraint
        web._nas_health = {"free_gb": 5000.0}

        est = web._estimate_data_rate("all")
        assert 120 <= est["min_local_buffer_min"] <= 150
        assert est["min_local_buffer_module"] == "A"
        assert est["supported_minutes"] == est["min_local_buffer_min"]

    def test_share_is_the_constraint_when_local_disks_are_roomy(self):
        web, facade = _make_web_with_facade()
        facade.get_modules_by_target.return_value = {
            "cam_a": {"name": "A", "type": "camera"}}
        facade.get_module_configs.return_value = {
            "cam_a": {"target_config": {"camera": {"bitrate_mb": 2, "fps": 30}}}}
        facade.get_module_health.return_value = {
            "cam_a": {"disk_used_gb": 1.0, "disk_total_gb": 1000.0}}
        web._nas_health = {"free_gb": 10.0}  # small share
        est = web._estimate_data_rate("all")
        assert est["supported_minutes"] == round(est["share_runway_hours"] * 60)
        assert est["min_local_buffer_min"] > est["supported_minutes"]


class TestNasHistoryCsv:
    def test_is_a_generator_with_header_and_rows(self):
        web = _make_web()
        web._nas_history.extend([(100.0, 10, 100), (200.0, 5, 100)])
        rows = list(web._nas_history_csv())
        assert rows[0].startswith("timestamp_utc,timestamp_epoch,free_bytes")
        assert len(rows) == 3
        assert ",10,100,10.0" in rows[1]

    def test_hours_filter(self):
        web = _make_web()
        now = time.time()
        web._nas_history.extend([(now - 7200, 1, 10), (now - 60, 2, 10)])
        rows = list(web._nas_history_csv(hours=1))
        assert len(rows) == 2  # header + the one recent sample


class TestDataRateHistory:
    def test_sample_appends_fleet_and_per_recording_module(self):
        web = _make_web()
        overview = {
            "data_rate": {"recording_mb_per_min": 61.3},
            "disks": [
                {"module_id": "cam_a", "recording": True,
                 "est_mb_per_min": 15.2, "measured_mb_per_min": 14.8},
                {"module_id": "mic_a", "recording": True,
                 "est_mb_per_min": 46.1, "measured_mb_per_min": None},
                {"module_id": "cam_b", "recording": False,
                 "est_mb_per_min": 15.2, "measured_mb_per_min": None},
            ],
        }
        web._sample_data_rate_history(1000.0, overview)
        assert len(web._data_rate_history) == 1
        ts, fleet, per = web._data_rate_history[0]
        assert ts == 1000.0
        assert fleet == 61.3
        # measured preferred; non-recording module excluded
        assert per == {"cam_a": 14.8, "mic_a": 46.1}

    def test_sample_prunes_by_age(self):
        web = _make_web()
        old = 1000.0
        recent = old + web._DATA_RATE_HISTORY_RETENTION_S + 10
        web._data_rate_history.append((old, 5.0, {}))
        web._sample_data_rate_history(recent, {"data_rate": {}, "disks": []})
        assert [t for (t, _f, _p) in web._data_rate_history] == [recent]

    def test_sample_survives_a_malformed_overview(self):
        web = _make_web()
        web._sample_data_rate_history(1.0, {})  # no data_rate / disks keys
        assert list(web._data_rate_history) == [(1.0, 0.0, {})]

    def test_csv_has_header_and_rows(self):
        web = _make_web()
        web._data_rate_history.extend([
            (100.0, 15.0, {"cam_a": 15.0}),
            (200.0, 0.0, {}),
        ])
        rows = list(web._data_rate_history_csv())
        assert rows[0].startswith(
            "timestamp_utc,timestamp_epoch,fleet_mb_per_min,recording_modules")
        assert len(rows) == 3
        assert ",15.0,1," in rows[1]
        assert ',0.0,0,{}' in rows[2]

    def test_csv_hours_filter(self):
        web = _make_web()
        now = time.time()
        web._data_rate_history.extend([(now - 7200, 1.0, {}), (now - 60, 2.0, {})])
        assert len(list(web._data_rate_history_csv(hours=1))) == 2  # header + 1

    def test_socket_handler_emits_downsampled_fleet_series(self):
        web, facade = _make_web_with_facade()
        facade.get_recording_sessions.return_value = {}
        facade.get_module_health.return_value = {}
        facade.get_modules.return_value = {}
        web._data_rate_history.extend([(float(i), float(i), {}) for i in range(5)])
        client = _connected_client(web)
        client.emit("get_data_rate_history")
        msgs = {m["name"]: m["args"][0] for m in client.get_received()}
        assert "data_rate_history" in msgs
        assert msgs["data_rate_history"]["samples"] == [[float(i), float(i)] for i in range(5)]


class TestStorageSocketHandlers:
    def test_get_storage_overview_emits(self):
        web, facade = _make_web_with_facade()
        facade.get_recording_sessions.return_value = {}
        facade.get_module_health.return_value = {}
        facade.get_modules.return_value = {}
        client = _connected_client(web)
        client.emit("get_storage_overview")
        names = [m["name"] for m in client.get_received()]
        assert "storage_overview" in names

    def test_get_nas_history_downsamples_and_filters(self):
        web, _facade = _make_web_with_facade()
        now = time.time()
        web._NAS_HISTORY_MAX_POINTS = 5
        web._nas_history.extend((now - i * 60, i, 1000) for i in range(50, 0, -1))
        client = _connected_client(web)
        client.emit("get_nas_history", {"hours": 1})
        payload = next(m["args"][0] for m in client.get_received()
                       if m["name"] == "nas_history")
        assert len(payload["samples"]) <= 5
        assert payload["retention_days"] >= 1


class TestFirstRunSetup:
    """The first-run setup modal's backend: a sentinel written by
    saviour-config on a role/type change, surfaced over Socket.IO and cleared
    by `complete_first_run`."""

    def _sentinel(self, tmpdir, body="reason=role\ntype=habitat\n"):
        path = os.path.join(tmpdir, "first_run")
        with open(path, "w") as f:
            f.write(body)
        return path

    def test_no_sentinel_means_not_needed(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            web, _facade = _make_web_with_facade()
            missing = os.path.join(tmpdir, "nope")
            with patch("src.controller.web._FIRST_RUN_SENTINEL", missing):
                client = _connected_client(web)
                client.emit("get_first_run_state")
                payload = next(m["args"][0] for m in client.get_received()
                               if m["name"] == "first_run_state")
            assert payload == {"needed": False}

    def test_connect_emits_first_run_state_when_sentinel_present(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            web, facade = _make_web_with_facade()
            facade.get_config.return_value = {
                "controller": {"name": "", "location": ""}}
            with patch("src.controller.web._FIRST_RUN_SENTINEL",
                       self._sentinel(tmpdir)):
                client = web.socketio.test_client(web.app)
                payload = next(m["args"][0] for m in client.get_received()
                               if m["name"] == "first_run_state")
            assert payload["needed"] is True
            assert payload["reason"] == "role"
            assert payload["provisioned_type"] == "habitat"

    def test_get_first_run_state_prefills_current_name(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            web, facade = _make_web_with_facade()
            facade.get_config.return_value = {
                "controller": {"name": "Rig A", "location": "Room 5"}}
            with patch("src.controller.web._FIRST_RUN_SENTINEL",
                       self._sentinel(tmpdir)):
                client = _connected_client(web)
                client.emit("get_first_run_state")
                payload = next(m["args"][0] for m in client.get_received()
                               if m["name"] == "first_run_state")
            assert payload["name"] == "Rig A"
            assert payload["location"] == "Room 5"

    def test_complete_first_run_requires_login(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            web, facade = _make_web_with_facade()
            sentinel = self._sentinel(tmpdir)
            with patch("src.controller.web._FIRST_RUN_SENTINEL", sentinel):
                client = _connected_client(web)
                client.emit("complete_first_run", {"name": "X"})
            facade.set_config.assert_not_called()
            assert os.path.exists(sentinel)  # not cleared

    def test_complete_first_run_rejects_empty_name(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            web, facade = _make_web_with_facade()
            facade.get_config.return_value = {"controller": {}}
            sentinel = self._sentinel(tmpdir)
            with patch("src.controller.web._FIRST_RUN_SENTINEL", sentinel):
                client = _connected_client(web)
                _login(web, client, tmpdir)
                client.emit("complete_first_run", {"name": "   "})
                names = [m["name"] for m in client.get_received()]
            assert "first_run_error" in names
            facade.set_config.assert_not_called()
            assert os.path.exists(sentinel)

    def test_complete_first_run_saves_and_clears_sentinel(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            web, facade = _make_web_with_facade()
            facade.get_config.return_value = {"controller": {}}
            sentinel = self._sentinel(tmpdir)
            with patch("src.controller.web._FIRST_RUN_SENTINEL", sentinel):
                client = _connected_client(web)
                _login(web, client, tmpdir)
                client.emit("complete_first_run",
                            {"name": "  Habitat A  ", "location": " Room 2 "})
                payloads = {m["name"]: m["args"][0] if m["args"] else None
                            for m in client.get_received()}
            facade.set_config.assert_called_once_with(
                {"controller": {"name": "Habitat A", "location": "Room 2"}})
            assert not os.path.exists(sentinel)
            assert payloads["first_run_state"] == {"needed": False}


# ---------------------------------------------------------------------------
# Habitat Session socket handlers
# ---------------------------------------------------------------------------

class TestHabitatSessionHandlers:
    def test_estimate_habitat_volume_no_auth(self):
        web, facade = _make_web_with_facade()
        facade.estimate_habitat_volume.return_value = {
            "success": True, "projected_bytes_total": 42, "plans": [],
        }
        client = _connected_client(web)
        client.emit("estimate_habitat_volume",
                    {"plans": [{"plan_id": "a"}], "expected_minutes": 1440})
        rec = client.get_received()
        facade.estimate_habitat_volume.assert_called_once_with(
            [{"plan_id": "a"}], 1440.0)
        assert rec[0]["name"] == "habitat_volume_estimate"
        assert rec[0]["args"][0]["projected_bytes_total"] == 42

    def test_estimate_session_projection_no_auth(self):
        web, facade = _make_web_with_facade()
        facade.estimate_session_projection.return_value = {
            "success": True, "gb_per_day": 12.3, "fits": True,
        }
        client = _connected_client(web)
        client.emit("estimate_session_projection",
                    {"session_name": "hab", "horizon_minutes": 4320})
        rec = client.get_received()
        facade.estimate_session_projection.assert_called_once_with("hab", 4320)
        assert rec[0]["name"] == "session_projection_estimate"
        assert rec[0]["args"][0]["gb_per_day"] == 12.3

    def test_set_session_expected_duration_requires_login(self):
        web, facade = _make_web_with_facade()
        client = _connected_client(web)
        client.emit("set_session_expected_duration",
                    {"session_name": "hab", "minutes": 4320})
        assert client.get_received()[0]["name"] == "session_error"
        facade.set_session_expected_duration.assert_not_called()

    def test_set_session_expected_duration_forwards_and_surfaces_errors(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            web, facade = _make_web_with_facade()
            facade.set_session_expected_duration.return_value = {"result": "success"}
            client = _connected_client(web)
            _login(web, client, tmpdir)

            client.emit("set_session_expected_duration",
                        {"session_name": "hab", "minutes": 4320})
            facade.set_session_expected_duration.assert_called_once_with("hab", 4320)

            facade.set_session_expected_duration.return_value = {
                "result": "error", "error": "Not a Habitat Session"}
            client.get_received()
            client.emit("set_session_expected_duration",
                        {"session_name": "hab", "minutes": None})
            assert client.get_received()[-1]["name"] == "session_error"

    def test_pause_and_resume_require_login(self):
        web, facade = _make_web_with_facade()
        client = _connected_client(web)
        client.emit("pause_session", {"session_name": "hab"})
        client.emit("resume_session", {"session_name": "hab"})
        names = [m["name"] for m in client.get_received()]
        assert names == ["session_error", "session_error"]
        facade.pause_session.assert_not_called()
        facade.resume_session.assert_not_called()

    def test_pause_and_resume_after_login(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            web, facade = _make_web_with_facade()
            facade.pause_session.return_value = {"success": True}
            facade.resume_session.return_value = {"success": True}
            client = _connected_client(web)
            _login(web, client, tmpdir)
            client.emit("pause_session", {"session_name": "hab"})
            client.emit("resume_session", {"session_name": "hab"})
            client.get_received()
        facade.pause_session.assert_called_once_with("hab")
        facade.resume_session.assert_called_once_with("hab")

    def test_pause_error_is_surfaced(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            web, facade = _make_web_with_facade()
            facade.pause_session.return_value = {
                "success": False, "error": "Session is stopped, not active"}
            client = _connected_client(web)
            _login(web, client, tmpdir)
            client.emit("pause_session", {"session_name": "hab"})
            rec = client.get_received()
        assert rec[0]["name"] == "session_error"
        assert "stopped" in rec[0]["args"][0]["error"]

    def test_create_habitat_session_success(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            web, facade = _make_web_with_facade()
            facade.create_habitat_session.return_value = {
                "success": True, "session_name": "hab"}
            client = _connected_client(web)
            _login(web, client, tmpdir)
            with patch.object(web, "_check_nas_free_space", return_value=None), \
                 patch.object(web, "_write_session_metadata"):
                client.emit("create_habitat_session", {
                    "session_name": "hab",
                    "plans": [{"plan_id": "cams", "modules": ["c1"]}],
                })
                rec = client.get_received()
        facade.create_habitat_session.assert_called_once()
        assert rec[0]["name"] == "create_session_result"
        assert rec[0]["args"][0]["session_name"] == "hab"

    def test_create_habitat_session_error(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            web, facade = _make_web_with_facade()
            facade.create_habitat_session.return_value = {
                "success": False, "error": "module(s) offline: c1"}
            client = _connected_client(web)
            _login(web, client, tmpdir)
            with patch.object(web, "_check_nas_free_space", return_value=None):
                client.emit("create_habitat_session", {
                    "session_name": "hab", "plans": [{"plan_id": "a"}]})
                rec = client.get_received()
        assert rec[0]["name"] == "session_error"
        assert "offline" in rec[0]["args"][0]["error"]


# ---------------------------------------------------------------------------
# Compose ("aggregated video") socket handlers
# ---------------------------------------------------------------------------

class TestComposeHandlers:
    @pytest.fixture(autouse=True)
    def _own_jobs_file(self, tmp_path, monkeypatch):
        # The worker loads its saved history from compose.JOBS_FILE; on a
        # controller that's the real render history, so keep tests off it.
        monkeypatch.setattr(compose, "JOBS_FILE", str(tmp_path / "compose_jobs.json"))

    def test_get_compose_jobs_empty_before_first_use(self):
        web, _ = _make_web_with_facade()
        client = _connected_client(web)
        client.emit("get_compose_jobs")
        rec = client.get_received()
        assert rec[0]["name"] == "compose_jobs"
        assert rec[0]["args"][0] == {"jobs": []}

    def test_cancel_compose_job_no_worker(self):
        web, _ = _make_web_with_facade()
        client = _connected_client(web)
        client.emit("cancel_compose_job", {"job_id": "x"})
        rec = client.get_received()
        assert rec[0]["name"] == "compose_job_cancelled"
        assert rec[0]["args"][0] == {"job_id": "x", "ok": False}

    def test_compose_session_video_rejects_bad_spec(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            web, _ = _make_web_with_facade()
            client = _connected_client(web)
            _login(web, client, tmpdir)
            client.emit("compose_session_video", {"session_name": "bad name!"})
            rec = client.get_received()
        assert rec[0]["name"] == "compose_job_rejected"
        assert "session_name" in rec[0]["args"][0]["error"]

    def test_compose_session_video_accepts_valid_spec(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            web, _ = _make_web_with_facade()
            client = _connected_client(web)
            _login(web, client, tmpdir)
            fake_worker = MagicMock()
            fake_worker.submit.return_value = MagicMock(
                summary=lambda: {"id": "j1", "state": "queued"})
            with patch.object(web, "_get_compose_worker", return_value=fake_worker):
                client.emit("compose_session_video", {
                    "session_name": "sess", "layout": "grid"})
                rec = client.get_received()
        fake_worker.submit.assert_called_once()
        assert rec[0]["name"] == "compose_job_accepted"


# ---------------------------------------------------------------------------
# Post-Process: ephys upload + align
# ---------------------------------------------------------------------------

class TestEphysHandlers:
    def test_run_ephys_align_requires_login(self):
        web, _ = _make_web_with_facade()
        client = _connected_client(web)
        client.emit("run_ephys_align", {"session_name": "sess"})
        assert client.get_received()[0]["name"] == "session_error"

    def test_run_ephys_align_rejects_bad_session(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            web, _ = _make_web_with_facade()
            client = _connected_client(web)
            _login(web, client, tmpdir)
            client.emit("run_ephys_align", {"session_name": "bad name!"})
            rec = client.get_received()
        assert rec[0]["name"] == "ephys_align_update"
        assert rec[0]["args"][0]["state"] == "error"

    def test_ephys_upload_rejects_without_token(self):
        web = _make_web()
        resp = web.app.test_client().post("/api/ephys/upload?session=sess", data={})
        assert resp.status_code == 401

    def test_ephys_upload_rejects_bad_session_name(self):
        web = _make_web()
        with patch.object(web, "_check_download_token", return_value=True):
            resp = web.app.test_client().post(
                "/api/ephys/upload?session=bad%20name", data={})
        assert resp.status_code == 400

    @staticmethod
    def _upload(share):
        from src.controller.tests.test_ephys_accel import make_recording
        ephys = os.path.join(share, "sess", "_ephys")
        make_recording(ephys, "exp1/recording1", 1_000_000, [(0, 0)] * 3)
        return ephys

    def test_get_ephys_info_lists_recordings_and_results(self):
        with tempfile.TemporaryDirectory() as share:
            ephys = self._upload(share)
            os.makedirs(os.path.join(ephys, "accel", "A1"))
            with open(os.path.join(ephys, "accel", "A1", "summary.json"), "w") as f:
                json.dump({"port": "A1", "aligned": False}, f)
            web, _ = _make_web_with_facade(**{"export.mount_path": share})
            client = _connected_client(web)
            client.emit("get_ephys_info", {"session_name": "sess"})
            info = _last(client.get_received(), "ephys_info")
        assert info["uploaded"] is True
        assert [r["rel"] for r in info["recordings"]] == ["exp1/recording1"]
        assert info["recordings"][0]["aux_ports"] == ["A1"]
        # no TTL log in this session, but a single recording is accepted
        assert info["matched"]["rel"] == "exp1/recording1"
        assert info["accel"]["A1"]["port"] == "A1"
        assert info["accel"]["A1"]["processed_at"] > 0      # for the job list

    def test_get_ephys_info_reports_when_the_model_was_fitted(self):
        with tempfile.TemporaryDirectory() as share:
            ephys = self._upload(share)
            with open(os.path.join(ephys, "model.json"), "w") as f:
                json.dump({"r2": 1.0, "residual_max_ms": 0.2, "edges_used": 40}, f)
            web, _ = _make_web_with_facade(**{"export.mount_path": share})
            client = _connected_client(web)
            client.emit("get_ephys_info", {"session_name": "sess"})
            info = _last(client.get_received(), "ephys_info")
        assert info["model"]["residual_max_ms"] == 0.2
        assert info["model"]["fitted_at"] > 0

    def test_get_ephys_info_without_upload(self):
        with tempfile.TemporaryDirectory() as share:
            web, _ = _make_web_with_facade(**{"export.mount_path": share})
            client = _connected_client(web)
            client.emit("get_ephys_info", {"session_name": "sess"})
            info = _last(client.get_received(), "ephys_info")
        assert info["uploaded"] is False and info["recordings"] == []

    def test_run_ephys_accel_requires_login(self):
        web, _ = _make_web_with_facade()
        client = _connected_client(web)
        client.emit("run_ephys_accel", {"session_name": "sess"})
        assert client.get_received()[0]["name"] == "session_error"

    def _run_accel(self, share, tmpdir, params):
        """Emit run_ephys_accel with the job thread run inline and the
        subprocess faked; returns (updates, the command it would run)."""
        web, _ = _make_web_with_facade(**{"export.mount_path": share})
        client = _connected_client(web)
        _login(web, client, tmpdir)
        done = MagicMock(returncode=0, stderr="",
                         stdout=json.dumps({"ok": True, "aligned": False,
                                            "calibration": "auto"}))

        class _Inline:
            def __init__(self, target, **_kw):
                self.target = target

            def start(self):
                self.target()

        with patch("src.controller.web.subprocess.run", return_value=done) as run, \
             patch("src.controller.web.threading.Thread", _Inline):
            client.emit("run_ephys_accel", {"session_name": "sess", **params})
            rec = client.get_received()
        updates = [r["args"][0] for r in rec if r["name"] == "ephys_accel_update"]
        return updates, (run.call_args[0][0] if run.called else None)

    def test_run_ephys_accel_runs_the_module(self):
        with tempfile.TemporaryDirectory() as share, \
             tempfile.TemporaryDirectory() as tmpdir:
            self._upload(share)
            updates, cmd = self._run_accel(
                share, tmpdir, {"recording": "exp1/recording1", "port": "A1"})
        assert cmd[1:3] == ["-m", "src.controller.ephys_accel"]
        assert cmd[cmd.index("--recording") + 1] == "exp1/recording1"
        assert cmd[cmd.index("--port") + 1] == "A1"
        assert [u["state"] for u in updates] == ["running", "done"]
        assert "ephys time only" in updates[-1]["stage"]

    def test_run_ephys_accel_rejects_unknown_recording_and_bad_port(self):
        with tempfile.TemporaryDirectory() as share, \
             tempfile.TemporaryDirectory() as tmpdir:
            self._upload(share)
            u1, cmd1 = self._run_accel(share, tmpdir, {"recording": "../etc"})
            u2, cmd2 = self._run_accel(share, tmpdir, {"port": "A1; rm"})
        assert cmd1 is None and u1[-1]["error"] == "unknown recording"
        assert cmd2 is None and u2[-1]["error"] == "invalid port"

    def test_get_ephys_accel_plot(self):
        with tempfile.TemporaryDirectory() as share:
            d = os.path.join(share, "sess", "_ephys", "accel", "A1")
            os.makedirs(d)
            with open(os.path.join(d, "plot.json"), "w") as f:
                json.dump({"t_s": [0.0], "series": {}}, f)
            web, _ = _make_web_with_facade(**{"export.mount_path": share})
            client = _connected_client(web)
            client.emit("get_ephys_accel_plot", {"session_name": "sess", "port": "A1"})
            ok = _last(client.get_received(), "ephys_accel_plot")
            client.emit("get_ephys_accel_plot", {"session_name": "sess", "port": "../x"})
            bad = _last(client.get_received(), "ephys_accel_plot")
        assert ok["plot"]["t_s"] == [0.0]
        assert bad["error"] == "invalid request"


class TestSessionDiagnosticsHandler:
    def test_requires_login(self):
        web, _ = _make_web_with_facade()
        client = _connected_client(web)
        client.emit("get_session_diagnostics", {"session_name": "sess1"})
        assert client.get_received()[0]["name"] == "auth_required"

    def test_rejects_bad_session_name(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            web, _ = _make_web_with_facade()
            client = _connected_client(web)
            _login(web, client, tmpdir)
            client.emit("get_session_diagnostics", {"session_name": "bad name!"})
            rec = client.get_received()
        assert rec[0]["name"] == "session_diagnostics_ready"
        assert rec[0]["args"][0]["error"] == "invalid session"

    def test_unknown_session_reports_error(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            web, facade = _make_web_with_facade()
            facade.get_recording_sessions.return_value = {}
            client = _connected_client(web)
            _login(web, client, tmpdir)
            client.emit("get_session_diagnostics", {"session_name": "nope"})
            # runs in a thread; the emit lands on the next drain
            deadline = time.time() + 3
            got = None
            while time.time() < deadline and got is None:
                for m in client.get_received():
                    if m["name"] == "session_diagnostics_ready":
                        got = m["args"][0]
                time.sleep(0.05)
        assert got and "unknown session" in got["error"]


# ---------------------------------------------------------------------------
# Dashboard "Saved Views"
# ---------------------------------------------------------------------------

class TestDashboardViewHandlers:
    def _web(self, tmpdir):
        web, _ = _make_web_with_facade()
        web.view_store = DashboardViewStore(
            views_dir=os.path.join(tmpdir, "dashboard_views"))
        return web

    def _view(self, name="Overview"):
        return {
            "name": name,
            "widgets": [{"id": "widget:health", "type": "health"}],
            "layout": {"widget:health": {"x": 0, "y": 0, "width": 340, "height": 300}},
        }

    def test_get_dashboard_views_empty(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            web = self._web(tmpdir)
            client = _connected_client(web)
            client.emit("get_dashboard_views")
            rec = client.get_received()
        assert rec[0]["name"] == "dashboard_views"
        assert rec[0]["args"][0] == {"views": [], "default_id": ""}

    def test_save_requires_login(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            web = self._web(tmpdir)
            client = _connected_client(web)
            client.emit("save_dashboard_view", self._view())
            rec = client.get_received()
            assert rec[0]["name"] == "dashboard_view_error"
            assert web.view_store.list() == []

    def test_save_then_broadcast_and_persist(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            web = self._web(tmpdir)
            client = _connected_client(web)
            _login(web, client, tmpdir)
            client.emit("save_dashboard_view", self._view("My Rig"))
            names = [e["name"] for e in client.get_received()]
            assert "dashboard_view_saved" in names
            assert "dashboard_views" in names
            stored = web.view_store.list()
            assert len(stored) == 1 and stored[0]["id"] == "my-rig"

    def test_save_invalid_emits_error(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            web = self._web(tmpdir)
            client = _connected_client(web)
            _login(web, client, tmpdir)
            client.emit("save_dashboard_view", {"name": "", "widgets": []})
            rec = client.get_received()
        assert rec[0]["name"] == "dashboard_view_error"

    def test_delete_and_set_default(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            web = self._web(tmpdir)
            client = _connected_client(web)
            _login(web, client, tmpdir)
            web.view_store.save({**self._view("Main"), "id": "main"})

            client.emit("set_default_dashboard_view", {"id": "main"})
            client.get_received()
            assert web.view_store.get_default_id() == "main"

            client.emit("delete_dashboard_view", {"id": "main"})
            rec = client.get_received()
            assert rec[-1]["name"] == "dashboard_views"
            assert web.view_store.list() == []
            assert web.view_store.get_default_id() == ""

    def test_set_default_unknown_emits_error(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            web = self._web(tmpdir)
            client = _connected_client(web)
            _login(web, client, tmpdir)
            client.emit("set_default_dashboard_view", {"id": "ghost"})
            rec = client.get_received()
        assert rec[0]["name"] == "dashboard_view_error"


class TestKnownStatusTypesDontReachVariantFallback:
    """Types the controller handles itself (or that are informational) must not
    fall to the variant's handle_special_module_status, which logged
    'No logic for ...' as a WARNING on every reconnect/export."""

    def test_known_types_skip_the_fallback(self):
        web, _ = _make_web_with_facade()
        web.handle_special_module_status = MagicMock(return_value=False)
        for t in ("export_ready", "export_failed", "sync_selftest_result",
                  "status", "streaming_started", "streaming_stopped"):
            web.handle_module_status("camera_d074", {"type": t})
        web.handle_special_module_status.assert_not_called()

    def test_unknown_type_still_reaches_the_fallback(self):
        web, _ = _make_web_with_facade()
        web.handle_special_module_status = MagicMock(return_value=False)
        web.handle_module_status("camera_d074", {"type": "variant_specific"})
        web.handle_special_module_status.assert_called_once()

    def test_reports_whether_it_was_handled(self):
        web, _ = _make_web_with_facade()
        web.handle_special_module_status = MagicMock(return_value=False)
        assert web.handle_module_status("m", {"type": "variant_specific"}) is False
        web.handle_special_module_status = MagicMock(return_value=True)
        assert web.handle_module_status("m", {"type": "arduino_state"}) is True
        assert web.handle_module_status("m", {"type": "export_ready"}) is True
        # The base class hook returns None: not handled.
        web2, _ = _make_web_with_facade()
        assert web2.handle_module_status("m", {"type": "variant_specific"}) is False


class TestMultiSessionDownload:
    """GET /api/sessions/zip?names=... and the get_sessions_size event,
    behind the session list's tick-to-download
    (docs/CHANGELOG.md, "Session list grouped by day")."""

    def _share(self, tmpdir):
        for name, files in {
            "s1": {"a.txt": "one", "20261009/cam/v.ts": "video"},
            "s2": {"b.txt": "two"},
        }.items():
            for rel, body in files.items():
                path = os.path.join(tmpdir, name, *rel.split("/"))
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(path, "w") as f:
                    f.write(body)
        return _make_web(**{"export.mount_path": tmpdir})

    def test_zips_each_session_under_its_own_folder(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            web = self._share(tmpdir)
            resp = web.app.test_client().get(
                f"/api/sessions/zip{_download_qs(web)}&names=s1,s2,s1")
            assert resp.status_code == 200
            assert resp.mimetype == "application/zip"
            assert "2-sessions" in resp.headers["Content-Disposition"]
            with zipfile.ZipFile(io.BytesIO(resp.data)) as zf:
                assert sorted(zf.namelist()) == [
                    "s1/20261009/cam/v.ts", "s1/a.txt", "s2/b.txt"]
                assert zf.read("s2/b.txt") == b"two"

    def test_missing_sessions_are_skipped(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            web = self._share(tmpdir)
            resp = web.app.test_client().get(
                f"/api/sessions/zip{_download_qs(web)}&names=gone,s2")
            assert resp.status_code == 200
            with zipfile.ZipFile(io.BytesIO(resp.data)) as zf:
                assert zf.namelist() == ["s2/b.txt"]

    def test_none_found_is_404(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            web = self._share(tmpdir)
            resp = web.app.test_client().get(
                f"/api/sessions/zip{_download_qs(web)}&names=gone")
            assert resp.status_code == 404

    def test_bad_names_rejected(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            web = self._share(tmpdir)
            client = web.app.test_client()
            for names in ["", "s1,bad!name", "s1,..", "s1,a/b"]:
                resp = client.get(
                    f"/api/sessions/zip{_download_qs(web)}&names={names}")
                assert resp.status_code == 400, names

    def test_requires_a_token(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            web = self._share(tmpdir)
            resp = web.app.test_client().get("/api/sessions/zip?names=s1")
            assert resp.status_code == 401

    def test_sizes_event_sums_each_session(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            self._share(tmpdir)
            web, _facade = _make_web_with_facade(**{"export.mount_path": tmpdir})
            client = _connected_client(web)
            client.emit("get_sessions_size", {"names": ["s1", "s2", "gone", "bad!"]})
            got = [m for m in client.get_received()
                   if m["name"] == "sessions_size_response"]
            assert got[0]["args"][0]["sizes"] == {"s1": 8, "s2": 3, "gone": 0}


class TestCropStatusForwarding:
    """camera_crop_updated carries the module's full config (for the
    controller to adopt), which includes the export share password -- it
    must never be forwarded to browsers."""

    def test_config_is_stripped_before_emitting(self):
        web, _ = _make_web_with_facade()
        client = _connected_client(web)
        web.handle_module_status("camera_ab12", {
            "type": "camera_crop_updated", "width": 1088, "height": 1088,
            "crop_rect": {"v": 2},
            "config": {"export": {"share_password": "hunter2"}},
        })
        events = [e for e in client.get_received() if e["name"] == "module_status"]
        assert len(events) == 1
        payload = events[0]["args"][0]
        assert "config" not in payload and "hunter2" not in json.dumps(payload)
        assert payload["width"] == 1088 and payload["module_id"] == "camera_ab12"

    def test_sync_selftest_state_and_result_reach_the_browser(self):
        web, _ = _make_web_with_facade()
        client = _connected_client(web)
        web.handle_module_status("microphone_ab12", {
            "type": "cmd_ack", "command": "sync_selftest", "result": "error",
            "message": "not while recording -- use sync_pulses"})
        web.handle_module_status("microphone_ab12", {
            "type": "sync_selftest_result", "status": "ok",
            "microphones": {"A1": {"median_ms": 0.1}}})
        got = {e["name"]: e["args"][0] for e in client.get_received()}
        assert got["sync_selftest_state"]["result"] == "error"
        assert got["sync_selftest_state"]["module_id"] == "microphone_ab12"
        assert got["sync_selftest_result"]["microphones"]["A1"]["median_ms"] == 0.1

    def test_module_config_updated_is_never_forwarded(self):
        """sync_selftest's stored offsets arrive with the whole config."""
        web, _ = _make_web_with_facade()
        client = _connected_client(web)
        web.handle_module_status("microphone_ab12", {
            "type": "module_config_updated", "reason": "sync_selftest",
            "config": {"export": {"share_password": "hunter2"}},
        })
        assert "hunter2" not in json.dumps(client.get_received())

    def test_crop_editing_status_is_forwarded(self):
        web, _ = _make_web_with_facade()
        client = _connected_client(web)
        web.handle_module_status("camera_ab12", {
            "type": "crop_editing", "enabled": True, "fov": [4056, 3040]})
        events = [e for e in client.get_received() if e["name"] == "module_status"]
        assert events and events[0]["args"][0]["fov"] == [4056, 3040]


class TestModuleTypeChange:
    def test_list_module_types_skips_template(self, tmp_path):
        from src.controller.web import list_module_types
        for t, conf in (("rfid", 'NAME="RFID"\nDESCRIPTION="Trovan"\n'),
                        ("template", 'NAME="T"\n'), ("nodir", None)):
            (tmp_path / t).mkdir()
            if conf:
                (tmp_path / t / "variant.conf").write_text(conf)
        assert list_module_types(str(tmp_path)) == [
            {"type": "rfid", "name": "RFID", "description": "Trovan"}]

    def test_get_module_types_answers_the_caller(self):
        web, _ = _make_web_with_facade()
        client = _connected_client(web)
        client.emit("get_module_types")
        events = [e for e in client.get_received() if e["name"] == "module_types"]
        types = {t["type"] for t in events[0]["args"][0]["types"]}
        assert "rfid" in types and "camera" in types and "template" not in types

    def test_old_id_forgotten_when_new_one_reports(self):
        web, facade = _make_web_with_facade()
        client = _connected_client(web)
        web.handle_module_status("camera_2904", {
            "type": "cmd_ack", "command": "change_module_type", "result": "success",
            "output": "Reconfiguring", "new_type": "rfid", "new_module_id": "rfid_2904"})
        facade.forget_module.assert_not_called()          # old row stays for now
        web.handle_module_status("rfid_2904", {"type": "heartbeat"})
        facade.forget_module.assert_called_once_with("camera_2904")
        stages = [e["args"][0]["stage"] for e in client.get_received()
                  if e["name"] == "module_type_change_result"]
        assert stages == ["success", "done"]

    def test_hardware_scan_is_relayed_once_finished(self):
        web, _ = _make_web_with_facade()
        client = _connected_client(web)
        web.handle_module_status("apa_arduino_2904", {
            "type": "cmd_ack", "command": "scan_hardware", "result": "started"})
        web.handle_module_status("apa_arduino_2904", {
            "type": "cmd_ack", "command": "scan_hardware", "result": "success",
            "items": [{"label": "Arduino/ACM", "value": "ttyACM0", "present": True}],
            "suggested": ["apa_arduino"], "current_type": "apa_arduino"})
        scans = [e["args"][0] for e in client.get_received()
                 if e["name"] == "module_hardware_scan"]
        assert len(scans) == 1
        assert scans[0]["ok"] and scans[0]["suggested"] == ["apa_arduino"]
        assert scans[0]["module_id"] == "apa_arduino_2904"

    def test_failed_change_keeps_the_module(self):
        web, facade = _make_web_with_facade()
        web.handle_module_status("camera_2904", {
            "type": "cmd_ack", "command": "change_module_type", "result": "error",
            "output": "nothing changed", "new_module_id": "rfid_2904"})
        web.handle_module_status("rfid_2904", {"type": "heartbeat"})
        facade.forget_module.assert_not_called()


class TestAudioLevels:
    def test_audio_levels_reach_socketio_not_sse(self):
        web, _ = _make_web_with_facade()
        client = _connected_client(web)
        q = web._event_subscribe()
        assert web.handle_module_status("microphone_ab12", {
            "type": "audio_levels", "timestamp": 2.0,
            "levels": [{"serial": "24E1", "label": "B3", "level_db": -52.0,
                        "peak_db": -40.0, "clip_pct": 0.0, "clipping": False}]})
        events = [e for e in client.get_received() if e["name"] == "audio_levels"]
        payload = events[0]["args"][0]
        assert payload["module_id"] == "microphone_ab12"
        assert payload["levels"][0]["label"] == "B3"
        assert q.empty()


class TestRfidStatus:
    """RFID reads/visits fanned out live (Socket.IO + SSE), the rfid_db
    settings push on save, and the Test connection relay."""

    def test_rfid_read_reaches_socketio_and_sse(self):
        web, _ = _make_web_with_facade()
        client = _connected_client(web)
        q = web._event_subscribe()
        web.handle_module_status("rfid_ab12", {
            "type": "rfid_read", "unit_address": 45,
            "transponder_id": "000807DC1F", "transponder_type": "Trovan Unique",
            "packet_ts": 1.5, "total_reads": 7})
        events = [e for e in client.get_received() if e["name"] == "rfid_read"]
        assert events[0]["args"][0]["module_id"] == "rfid_ab12"
        assert events[0]["args"][0]["transponder_id"] == "000807DC1F"
        sse = q.get_nowait()
        assert sse["type"] == "rfid_read" and sse["unit_address"] == 45

    def test_rfid_exit_forwarded(self):
        web, _ = _make_web_with_facade()
        q = web._event_subscribe()
        web.handle_module_status("rfid_ab12", {
            "type": "rfid_exit", "transponder_id": "AB", "duration_s": 3.2})
        assert q.get_nowait()["duration_s"] == 3.2

    def test_rfid_db_test_ack_emitted(self):
        web, _ = _make_web_with_facade()
        client = _connected_client(web)
        web.handle_module_status("rfid_ab12", {
            "type": "cmd_ack", "command": "rfid_db_test", "result": "error",
            "ok": False, "message": "refused"})
        events = [e for e in client.get_received()
                  if e["name"] == "rfid_db_test_result"]
        assert events[0]["args"][0] == {
            "module_id": "rfid_ab12", "ok": False, "message": "refused",
            "status": None}

    def test_save_pushes_rfid_db_only_when_changed(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            web, facade = _make_web_with_facade()
            facade.get_config.return_value = {"rfid_db": {"host": "old"}}
            facade.push_rfid_db_settings_to_all.return_value = {
                "sent": ["rfid_ab12"], "total": 1}
            client = _connected_client(web)
            _login(web, client, tmpdir)

            client.emit("save_controller_config",
                        {"config": {"rfid_db": {"host": "old"}}})
            facade.push_rfid_db_settings_to_all.assert_not_called()

            client.emit("save_controller_config",
                        {"config": {"rfid_db": {"host": "new"}}})
            facade.push_rfid_db_settings_to_all.assert_called_once()

    def test_test_rfid_db_requires_login_and_reports_bad_module(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            web, facade = _make_web_with_facade()
            client = _connected_client(web)
            client.emit("test_rfid_db", {"module_id": "rfid_ab12"})
            facade.test_rfid_db.assert_not_called()

            _login(web, client, tmpdir)
            facade.test_rfid_db.return_value = False
            client.emit("test_rfid_db", {"module_id": "cam1"})
            events = [e for e in client.get_received()
                      if e["name"] == "rfid_db_test_result"]
            assert events[0]["args"][0]["ok"] is False


class TestReleaseDhcpLease:
    def test_guest_is_refused_without_calling_facade(self):
        web, facade = _make_web_with_facade()
        client = _connected_client(web)
        client.emit("release_dhcp_lease", {"ip": "10.0.0.160", "mac": "aa:bb:cc:dd:ee:ff"})
        rec = client.get_received()
        assert rec[0]["name"] == "release_dhcp_lease_result"
        assert rec[0]["args"][0]["ok"] is False
        facade.release_dhcp_lease.assert_not_called()

    def test_admin_refusal_message_reaches_client(self):
        from src.controller.network_overview import LeaseReleaseError
        with tempfile.TemporaryDirectory() as tmpdir:
            web, facade = _make_web_with_facade()
            client = _connected_client(web)
            _login(web, client, tmpdir)
            facade.release_dhcp_lease.side_effect = LeaseReleaseError("answers ping")
            client.emit("release_dhcp_lease", {"ip": "10.0.0.160", "mac": "aa"})
            rec = client.get_received()
        result = next(r for r in rec if r["name"] == "release_dhcp_lease_result")["args"][0]
        assert result == {"ok": False, "ip": "10.0.0.160", "mac": "aa",
                          "detail": "answers ping"}


class TestDmxLighting:
    """dmx_lighting: config stays editable while it records (the schedule
    runs the animals' day), and its state reaches the frontend."""

    def test_config_save_allowed_while_lighting_records(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            web, facade = _make_web_with_facade()
            facade.is_module_recording.return_value = True
            facade.get_modules.return_value = {
                "dmx_lighting_ab12": {"type": "dmx_lighting"}}
            client = _connected_client(web)
            _login(web, client, tmpdir)
            cfg = {"dmx_lighting": {"schedule": {"lights_on": "06:30"}}}
            client.emit("save_module_config", {"id": "dmx_lighting_ab12", "config": cfg})
            facade.send_command.assert_called_once_with(
                "dmx_lighting_ab12", "set_config", cfg)

    def test_other_recording_modules_still_locked(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            web, facade = _make_web_with_facade()
            facade.is_module_recording.return_value = True
            facade.get_modules.return_value = {"camera_a": {"type": "camera"}}
            client = _connected_client(web)
            _login(web, client, tmpdir)
            client.emit("save_module_config", {"id": "camera_a", "config": {}})
            facade.send_command.assert_not_called()
            assert client.get_received()[-1]["name"] == "module_config_error"

    def test_type_falls_back_to_the_id(self):
        web, facade = _make_web_with_facade()
        facade.is_module_recording.return_value = True
        facade.get_modules.return_value = {}
        assert web._config_locked_module_ids(
            ["dmx_lighting_ab12", "camera_cd34"]) == ["camera_cd34"]

    def test_pushed_state_relayed(self):
        web, _ = _make_web_with_facade()
        client = _connected_client(web)
        web.handle_module_status("dmx_lighting_ab12", {
            "type": "lighting_state", "state": {"mode": "sunrise"}})
        ev = [e for e in client.get_received() if e["name"] == "lighting_state"]
        assert ev[0]["args"][0] == {"module_id": "dmx_lighting_ab12",
                                    "state": {"mode": "sunrise"}}

    def test_command_reply_relayed(self):
        web, _ = _make_web_with_facade()
        client = _connected_client(web)
        web.handle_module_status("dmx_lighting_ab12", {
            "type": "cmd_ack", "command": "set_override", "result": "error",
            "error": "unknown compartment(s): Z9", "state": {"mode": "day"}})
        ev = [e for e in client.get_received() if e["name"] == "lighting_state"]
        assert ev[0]["args"][0]["error"] == "unknown compartment(s): Z9"
        assert ev[0]["args"][0]["command"] == "set_override"


class TestRunControllerMend:
    """System page → controller Actions → Run mend: mend.sh in its own
    systemd unit, refused while a session is active."""

    def _emit(self, sessions_active=0, run_result=None, logged_in=True):
        with tempfile.TemporaryDirectory() as tmpdir:
            web, facade = _make_web_with_facade()
            facade.get_system_state = MagicMock(
                return_value={"sessions_active": sessions_active})
            client = _connected_client(web)
            if logged_in:
                _login(web, client, tmpdir)
                client.get_received()
            with patch("src.controller.web.subprocess.run",
                       return_value=run_result or MagicMock(returncode=0, stdout="", stderr="")
                       ) as run:
                client.emit("run_controller_mend")
            events = [(m["name"], m["args"][0] if m["args"] else None)
                      for m in client.get_received()]
            return events, run

    def test_blocked_without_login(self):
        events, run = self._emit(logged_in=False)
        assert events[0][0] == "auth_required"
        run.assert_not_called()

    def test_refused_while_a_session_is_active(self):
        events, run = self._emit(sessions_active=1)
        run.assert_not_called()
        status = [d for n, d in events if n == "controller_mend_status"]
        assert status and status[0]["ok"] is False

    def test_starts_mend_in_its_own_systemd_unit(self):
        events, run = self._emit()
        argv = run.call_args.args[0]
        assert argv[:3] == ["sudo", "systemd-run", "--unit=saviour-mend"]
        assert argv[-1].endswith("/mend.sh")
        status = [d for n, d in events if n == "controller_mend_status"]
        assert status and status[0]["ok"] is True

    def test_reports_already_running(self):
        busy = MagicMock(returncode=1, stdout="",
                         stderr="Unit saviour-mend.service was already loaded")
        events, _ = self._emit(run_result=busy)
        status = next(d for n, d in events if n == "controller_mend_status")
        assert status["ok"] is False and "already running" in status["message"]


class TestSessionProvenance:
    """session_metadata.json records the software versions and the module
    list a session started with (validation D3)."""

    def test_versions_and_modules(self):
        from src.controller.web import Web
        web = Web.__new__(Web)
        web.logger = MagicMock()
        web.facade = MagicMock()
        web.facade.get_modules_by_target.return_value = {
            "ttl_1": {"type": "ttl", "name": "TTL", "group": "g", "ip": "10.0.0.5",
                      "version": "v0.11-1-gabc", "status": "READY",
                      "build": "8f6ab93e4c026a9a", "build_state": "current"},
            "cam_2": {"type": "camera", "name": "Cam", "group": "g", "ip": "10.0.0.6",
                      "version": "v0.11-2-gdef"}}
        web.facade.build_sync.reference = "8f6ab93e4c026a9a"
        p = web._session_provenance("g")
        assert p["software_version"]
        assert p["software_build"] == "8f6ab93e4c026a9a"
        assert [m["id"] for m in p["modules"]] == ["cam_2", "ttl_1"]
        assert p["modules"][1] == {"id": "ttl_1", "type": "ttl", "name": "TTL", "group": "g",
                                   "ip": "10.0.0.5", "version": "v0.11-1-gabc",
                                   "build": "8f6ab93e4c026a9a", "build_state": "current"}

    def test_module_lookup_failure_still_writes(self):
        from src.controller.web import Web
        web = Web.__new__(Web)
        web.logger = MagicMock()
        web.facade = MagicMock()
        web.facade.get_modules_by_target.side_effect = RuntimeError("boom")
        assert web._session_provenance("all")["modules"] == []


def test_socketio_accepts_a_large_polling_batch():
    """Before the websocket is up a page's opening requests share one polling
    POST; engineio's default cap (16) dropped the lot on a busy page."""
    from engineio.payload import Payload

    from src.controller import web

    assert Payload.max_decode_packets == web.SOCKETIO_MAX_DECODE_PACKETS >= 64


class TestReleasePackageUpload:
    """A release the browser downloaded from the release site is staged only
    if it is exactly what was published (plans/rig-updates.md)."""

    @staticmethod
    def _zip(version):
        import io
        import zipfile
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr(f"saviour-{version}/src/__version__.py",
                       f'__version__ = "{version}"\n')
        return buf.getvalue()

    def _upload(self, tmp_path, data, sha, tag):
        from src.controller import system_update as su
        store = str(tmp_path / "updates")
        os.makedirs(store)
        with patch.object(su, "UPDATE_STORE", store), \
                patch.object(su, "UPDATE_ZIP", os.path.join(store, "z.zip")), \
                patch.object(su, "UPDATE_META", os.path.join(store, "m.json")):
            web, _facade = _make_web_with_facade()
            client = _connected_client(web)
            _login(web, client, str(tmp_path))
            client.emit("upload_update_start", {
                "filename": f"saviour-{tag}.zip", "total_chunks": 1,
                "total_bytes": len(data), "expected_sha256": sha, "tag": tag})
            client.emit("upload_update_chunk", {"index": 0, "data": data})
            events = {e["name"]: e["args"][0] for e in client.get_received()}
        return events, store

    def test_published_package_is_staged_as_its_tag(self, tmp_path):
        import hashlib
        data = self._zip("v0.13")
        events, store = self._upload(tmp_path, data,
                                     hashlib.sha256(data).hexdigest(), "v0.13")
        meta = events["upload_update_complete"]
        assert meta["version"] == "v0.13" and meta["source"] == "release-site"
        assert os.path.exists(os.path.join(store, "z.zip"))

    def test_corrupt_download_is_refused(self, tmp_path):
        data = self._zip("v0.13")
        events, store = self._upload(tmp_path, data, "0" * 64, "v0.13")
        assert "SHA-256" in events["upload_update_error"]["error"]
        assert "upload_update_complete" not in events
        assert not os.path.exists(os.path.join(store, "z.zip"))
