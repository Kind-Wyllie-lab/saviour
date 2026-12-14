"""
Tests for src/controller/recording.py session lifecycle.

Scheduled start/stop time-window logic already has dedicated coverage in
test_recording_schedule.py -- this file covers session creation/deletion,
module lifecycle events (offline/back online/export updates), the stop/
confirm handshake, and the filesystem-touching helpers (share-writable
probe, NAS space, session persistence), all with self.facade mocked and
the background monitor thread suppressed so it never actually runs during
a test.
"""

import json
import os
import tempfile
import threading
import time
from datetime import UTC, datetime
from unittest.mock import MagicMock, patch

import src.controller.recording as recording_module
from src.controller.recording import Recording, RecordingSession, SessionState


def _make_recording(sessions_file: str | None = None, **config_overrides) -> tuple:
    """A Recording instance with the background monitor thread suppressed
    (Thread is patched during __init__ so _monitor_sessions never actually
    starts looping) and a MagicMock facade wired up with defaults that pass
    the PTP gate most lifecycle methods check before acting.

    SESSIONS_FILE is repointed at a fresh temp path per call (unless the
    caller supplies its own, for tests that specifically exercise
    persistence) — it's a module-level constant pointing at a real
    filesystem path (/var/lib/saviour/controller/sessions.json), and without
    this every test in the process reads/writes the *same* file, so one
    test's sessions leak into the next (and, on a real deployment, running
    these tests would read/write the live controller's actual session
    state)."""
    recording_module.SESSIONS_FILE = sessions_file or os.path.join(tempfile.mkdtemp(), "sessions.json")
    with patch("src.controller.recording.threading.Thread"):
        rec = Recording()
    facade = MagicMock()
    facade.get_config.return_value = config_overrides or {}
    facade.get_module_health.return_value = {
        "status": "online", "last_heartbeat": time.time(), "ptp4l_offset_ns": 1000,
    }
    facade.is_module_recording.return_value = True
    rec.facade = facade
    rec._check_share_writable = lambda: None  # bypass the real /home/pi/... probe
    return rec, facade


def _session(**overrides) -> RecordingSession:
    defaults = dict(session_name="exp1", target="camera", state=SessionState.ACTIVE)
    defaults.update(overrides)
    return RecordingSession(**defaults)


# ---------------------------------------------------------------------------
# Tier A: pure logic -- no facade involved
# ---------------------------------------------------------------------------

class TestFormatSessionName:
    def test_appends_target_and_timestamp(self):
        rec, _facade = _make_recording()
        name = rec._format_session_name("my exp", "camera")
        assert name.startswith("my_exp-camera-")

    def test_all_target_omits_target_segment(self):
        rec, _facade = _make_recording()
        name = rec._format_session_name("my exp", "all")
        assert name.startswith("my_exp-")
        assert "-all-" not in name

    def test_strips_unsafe_characters(self):
        rec, _facade = _make_recording()
        name = rec._format_session_name("weird!!name??", "all")
        assert name.startswith("weirdname-")


class TestBusyModules:
    def test_no_sessions_returns_empty_set(self):
        rec, _facade = _make_recording()
        assert rec._busy_modules() == set()

    def test_only_active_sessions_claim_their_modules(self):
        rec, _facade = _make_recording()
        rec.sessions["active1"] = _session(
            session_name="active1", state=SessionState.ACTIVE, modules=["cam1"]
        )
        rec.sessions["sched1"] = _session(
            session_name="sched1", state=SessionState.SCHEDULED, modules=["cam2"]
        )
        rec.sessions["stopped1"] = _session(
            session_name="stopped1", state=SessionState.STOPPED, modules=["cam3"]
        )
        assert rec._busy_modules() == {"cam1"}


class TestGetSessionNameFromTarget:
    def test_no_sessions_returns_none(self):
        rec, _facade = _make_recording()
        assert rec.get_session_name_from_target("all") is None

    def test_all_matches_the_single_non_stopped_session(self):
        rec, _facade = _make_recording()
        rec.sessions["exp1"] = _session(state=SessionState.ACTIVE)
        assert rec.get_session_name_from_target("all") == "exp1"

    def test_all_is_ambiguous_with_multiple_non_stopped_sessions(self):
        rec, _facade = _make_recording()
        rec.sessions["exp1"] = _session(session_name="exp1", state=SessionState.ACTIVE)
        rec.sessions["exp2"] = _session(
            session_name="exp2", state=SessionState.SCHEDULED
        )
        assert rec.get_session_name_from_target("all") is None

    def test_matches_session_containing_the_module(self):
        rec, _facade = _make_recording()
        rec.sessions["exp1"] = _session(modules=["cam1", "cam2"])
        assert rec.get_session_name_from_target("cam2") == "exp1"

    def test_stopped_sessions_are_ignored(self):
        rec, _facade = _make_recording()
        rec.sessions["exp1"] = _session(state=SessionState.STOPPED, modules=["cam1"])
        assert rec.get_session_name_from_target("cam1") is None


class TestSimpleGetters:
    def test_recording_status_true_when_any_session_active(self):
        rec, _facade = _make_recording()
        rec.sessions["exp1"] = _session(state=SessionState.SCHEDULED)
        assert rec.get_recording_status() is False
        rec.sessions["exp2"] = _session(session_name="exp2", state=SessionState.ACTIVE)
        assert rec.get_recording_status() is True

    def test_get_active_recording_sessions_filters_by_state(self):
        rec, _facade = _make_recording()
        rec.sessions["active"] = _session(
            session_name="active", state=SessionState.ACTIVE
        )
        rec.sessions["stopped"] = _session(
            session_name="stopped", state=SessionState.STOPPED
        )
        assert list(rec.get_active_recording_sessions().keys()) == ["active"]


# ---------------------------------------------------------------------------
# Tier B: session lifecycle -- facade mocked
# ---------------------------------------------------------------------------

class TestCreateSession:
    def test_rejects_empty_name(self):
        rec, _facade = _make_recording()
        result = rec.create_session("   ", "camera")
        assert result == {"success": False, "error": "Session name cannot be empty"}

    def test_rejects_when_share_not_writable(self):
        rec, _facade = _make_recording()
        rec._check_share_writable = lambda: "disk full"
        result = rec.create_session("exp1", "camera")
        assert result == {"success": False, "error": "disk full"}

    def test_rejects_when_no_modules_online(self):
        rec, facade = _make_recording()
        facade.get_modules_by_target.return_value = {}
        result = rec.create_session("exp1", "camera")
        assert result["success"] is False
        assert "No online modules" in result["error"]

    def test_rejects_when_modules_already_recording(self):
        rec, facade = _make_recording()
        rec.sessions["busy"] = _session(
            session_name="busy", state=SessionState.ACTIVE, modules=["cam1"]
        )
        facade.get_modules_by_target.return_value = {"cam1": {}}
        result = rec.create_session("exp1", "camera")
        assert result["success"] is False
        assert "cam1" in result["error"]

    def test_rejects_when_ptp_not_synced(self):
        rec, facade = _make_recording()
        facade.get_modules_by_target.return_value = {"cam1": {}}
        facade.get_module_health.return_value = {
            "status": "online",
            "last_heartbeat": time.time(),
            "ptp4l_offset_ns": 999_999,
        }
        result = rec.create_session("exp1", "camera")
        assert result["success"] is False
        assert "PTP" in result["error"]

    def test_success_creates_pending_session_without_starting_modules(self):
        """create_session() no longer auto-starts -- it creates a PENDING
        session (modules assigned, nothing recording) and returns; the
        operator's separate Start action (start_pending_session, via the
        unified force_start_session) is what actually dispatches
        start_recording. See TestStartPendingSession."""
        rec, facade = _make_recording()
        facade.get_modules_by_target.return_value = {"cam1": {}, "cam2": {}}

        result = rec.create_session(
            "exp1", "camera", duration_minutes=30, researcher="alice"
        )

        assert result["success"] is True
        session = rec.sessions[result["session_name"]]
        assert session.state == SessionState.PENDING
        assert session.modules == ["cam1", "cam2"]
        assert session.researcher == "alice"
        assert session.duration_minutes == 30
        assert session.module_stop_states == {}

        facade.send_command.assert_not_called()
        facade.update_sessions.assert_called_once_with(rec.sessions)

    def test_raw_name_bypasses_timestamp_suffix(self):
        rec, facade = _make_recording()
        facade.get_modules_by_target.return_value = {"cam1": {}}
        result = rec.create_session("exact_name", "camera", raw_name=True)
        assert result["session_name"] == "exact_name"


class TestUpdatePendingSession:
    """Editing a PENDING session's name/duration -- e.g. fixing a typo in
    the title or changing a timed duration before the operator presses
    Start. Locked once the session isn't PENDING any more."""

    def test_unknown_session_returns_error(self):
        rec, _facade = _make_recording()
        result = rec.update_pending_session("ghost", "new_name", 30)
        assert result["success"] is False

    def test_non_pending_session_rejected(self):
        rec, _facade = _make_recording()
        rec.sessions["exp1"] = _session(state=SessionState.ACTIVE)
        result = rec.update_pending_session("exp1", "exp1_renamed", 30)
        assert result["success"] is False
        assert rec.sessions["exp1"].session_name == "exp1"

    def test_no_new_name_keeps_current_name(self):
        rec, _facade = _make_recording()
        rec.sessions["exp1"] = _session(state=SessionState.PENDING, duration_minutes=30)
        result = rec.update_pending_session("exp1", None, 45)
        assert result == {"success": True, "session_name": "exp1"}
        assert rec.sessions["exp1"].duration_minutes == 45

    def test_duration_zero_clears_to_none(self):
        rec, _facade = _make_recording()
        rec.sessions["exp1"] = _session(state=SessionState.PENDING, duration_minutes=30)
        rec.update_pending_session("exp1", None, 0)
        assert rec.sessions["exp1"].duration_minutes is None

    def test_renames_session_and_moves_dict_key(self):
        rec, facade = _make_recording()
        rec.sessions["exp1"] = _session(state=SessionState.PENDING, duration_minutes=30)
        result = rec.update_pending_session("exp1", "exp1_fixed", 30)
        assert result == {"success": True, "session_name": "exp1_fixed"}
        assert "exp1" not in rec.sessions
        assert rec.sessions["exp1_fixed"].session_name == "exp1_fixed"
        facade.update_sessions.assert_called_once_with(rec.sessions)

    def test_new_name_sanitized_same_as_creation(self):
        rec, _facade = _make_recording()
        rec.sessions["exp1"] = _session(state=SessionState.PENDING)
        result = rec.update_pending_session("exp1", "weird!! name??", None)
        assert result["session_name"] == "weird_name"

    def test_rejects_when_sanitized_name_is_empty(self):
        rec, _facade = _make_recording()
        rec.sessions["exp1"] = _session(state=SessionState.PENDING)
        result = rec.update_pending_session("exp1", "!!??", None)
        assert result["success"] is False
        assert "exp1" in rec.sessions

    def test_rejects_collision_with_existing_session(self):
        rec, _facade = _make_recording()
        rec.sessions["exp1"] = _session(session_name="exp1", state=SessionState.PENDING)
        rec.sessions["exp2"] = _session(session_name="exp2", state=SessionState.PENDING)
        result = rec.update_pending_session("exp1", "exp2", None)
        assert result["success"] is False
        assert "exp1" in rec.sessions
        assert rec.sessions["exp1"].session_name == "exp1"

    def test_renaming_to_own_current_name_is_a_noop_not_a_collision(self):
        rec, _facade = _make_recording()
        rec.sessions["exp1"] = _session(session_name="exp1", state=SessionState.PENDING)
        result = rec.update_pending_session("exp1", "exp1", 30)
        assert result == {"success": True, "session_name": "exp1"}


class TestStartPendingSession:
    """create_session()'s counterpart -- re-validates everything fresh
    rather than reusing anything computed at creation time, since a
    session can sit PENDING for an arbitrary amount of time before an
    operator presses Start."""

    def test_unknown_session_returns_error(self):
        rec, _facade = _make_recording()
        result = rec.start_pending_session("ghost")
        assert result["success"] is False

    def test_non_pending_session_rejected(self):
        rec, _facade = _make_recording()
        rec.sessions["exp1"] = _session(state=SessionState.ACTIVE, modules=["cam1"])
        result = rec.start_pending_session("exp1")
        assert result["success"] is False

    def test_no_modules_online_rejected(self):
        rec, facade = _make_recording()
        rec.sessions["exp1"] = _session(state=SessionState.PENDING, modules=["cam1"])
        facade.get_modules_by_target.return_value = {}
        result = rec.start_pending_session("exp1")
        assert result["success"] is False
        assert "No online modules" in result["error"]

    def test_modules_now_busy_elsewhere_rejected(self):
        """A module could have been grabbed by another session while this
        one sat PENDING -- re-checked fresh at start time, not just at
        creation time."""
        rec, facade = _make_recording()
        rec.sessions["busy"] = _session(
            session_name="busy", state=SessionState.ACTIVE, modules=["cam1"]
        )
        rec.sessions["exp1"] = _session(state=SessionState.PENDING, modules=["cam1"])
        facade.get_modules_by_target.return_value = {"cam1": {}}
        result = rec.start_pending_session("exp1")
        assert result["success"] is False
        assert "cam1" in result["error"]

    def test_ptp_not_synced_rejected_and_stays_pending(self):
        rec, facade = _make_recording()
        rec.sessions["exp1"] = _session(state=SessionState.PENDING, modules=["cam1"])
        facade.get_modules_by_target.return_value = {"cam1": {}}
        facade.get_module_health.return_value = {
            "status": "online", "last_heartbeat": time.time(), "ptp4l_offset_ns": 999_999,
        }
        result = rec.start_pending_session("exp1")
        assert result["success"] is False
        assert "PTP" in result["error"]
        assert rec.sessions["exp1"].state == SessionState.PENDING

    def test_success_dispatches_start_recording_and_activates(self):
        rec, facade = _make_recording()
        rec.sessions["exp1"] = _session(
            state=SessionState.PENDING, modules=["cam1", "cam2"], duration_minutes=30,
        )
        facade.get_modules_by_target.return_value = {"cam1": {}, "cam2": {}}

        result = rec.start_pending_session("exp1")

        assert result == {"success": True}
        session = rec.sessions["exp1"]
        assert session.state == SessionState.ACTIVE
        assert session.module_stop_states == {"cam1": "recording", "cam2": "recording"}
        assert session.recording_start_at is not None
        assert session.timed_stop_at is not None

        dispatched = {(c.args[0], c.args[1]) for c in facade.send_command.call_args_list}
        assert dispatched == {
            ("cam1", "start_recording"), ("cam2", "start_recording"),
            ("cam1", "report_recording_state"), ("cam2", "report_recording_state"),
        }

    def test_success_with_no_duration_leaves_timed_stop_at_none(self):
        rec, facade = _make_recording()
        rec.sessions["exp1"] = _session(state=SessionState.PENDING, modules=["cam1"])
        facade.get_modules_by_target.return_value = {"cam1": {}}
        rec.start_pending_session("exp1")
        assert rec.sessions["exp1"].timed_stop_at is None


class TestForceStartSession:
    """The unified dispatcher the frontend's single force_start_session
    event now always calls -- routes to start_pending_session() for a
    PENDING session or the existing force_start_scheduled_session() for
    everything else, so "Start Recording" on a pending session and
    "Start Now" on a scheduled one share one wire event."""

    def test_unknown_session_returns_error(self):
        rec, _facade = _make_recording()
        result = rec.force_start_session("ghost")
        assert result["success"] is False

    def test_pending_session_routes_to_start_pending_session(self):
        rec, facade = _make_recording()
        rec.sessions["exp1"] = _session(state=SessionState.PENDING, modules=["cam1"])
        facade.get_modules_by_target.return_value = {"cam1": {}}
        result = rec.force_start_session("exp1")
        assert result["success"] is True
        assert rec.sessions["exp1"].state == SessionState.ACTIVE

    def test_scheduled_session_routes_to_force_start_scheduled_session(self):
        rec, _facade = _make_recording()
        rec.sessions["exp1"] = _session(scheduled=True, state=SessionState.SCHEDULED)
        rec._start_scheduled_session = lambda name, today: setattr(
            rec.sessions[name], "state", SessionState.ACTIVE
        )
        result = rec.force_start_session("exp1")
        assert result == {"success": True}


class TestCreateScheduledSession:
    def test_rejects_empty_name(self):
        rec, _facade = _make_recording()
        result = rec.create_scheduled_session("", "camera", "09:00", "17:00")
        assert result["success"] is False

    def test_rejects_missing_times(self):
        rec, _facade = _make_recording()
        result = rec.create_scheduled_session("exp1", "camera", "", "17:00")
        assert result["success"] is False

    def test_succeeds_even_with_no_modules_online_yet(self):
        rec, facade = _make_recording()
        facade.get_modules_by_target.return_value = {}
        result = rec.create_scheduled_session(
            "exp1", "camera", "09:00", "17:00", days=[0, 1]
        )
        assert result["success"] is True
        session = rec.sessions[result["session_name"]]
        assert session.state == SessionState.SCHEDULED
        assert session.scheduled_days == [0, 1]

    def test_logs_a_creation_event_with_schedule_provenance(self):
        rec, _facade = _make_recording()
        with patch.object(rec, "_log_session_event") as mock_log:
            rec.create_scheduled_session(
                "exp1", "camera", "18:00", "20:00", days=[0, 4],
                researcher="Andrew",
            )
        mock_log.assert_called_once()
        _name, level, message = mock_log.call_args[0]
        assert level == "INFO"
        assert "Scheduled session created" in message
        assert "18:00–20:00" in message
        assert "Mon, Fri" in message
        assert "researcher: Andrew" in message

    def test_creation_event_says_every_day_when_no_days_given(self):
        rec, _facade = _make_recording()
        with patch.object(rec, "_log_session_event") as mock_log:
            rec.create_scheduled_session("exp2", "camera", "09:00", "17:00")
        _name, _level, message = mock_log.call_args[0]
        assert "every day" in message


class TestDeleteSession:
    def test_unknown_session_returns_error(self):
        rec, _facade = _make_recording()
        assert rec.delete_session("ghost") == {"error": "Unknown session 'ghost'"}

    def test_active_session_cannot_be_deleted(self):
        rec, _facade = _make_recording()
        rec.sessions["exp1"] = _session(state=SessionState.ACTIVE)
        result = rec.delete_session("exp1")
        assert "error" in result
        assert "exp1" in rec.sessions

    def test_stopped_session_deleted_without_touching_files(self):
        rec, facade = _make_recording()
        rec.sessions["exp1"] = _session(state=SessionState.STOPPED)
        result = rec.delete_session("exp1", delete_files=False)
        assert result == {"success": True}
        assert "exp1" not in rec.sessions
        facade.update_sessions.assert_called_once_with(rec.sessions)

    def test_pending_session_can_be_discarded(self):
        """The "Discard" action on a never-started session is just
        delete_session() -- no dedicated backend method needed. Confirmed
        safe: PENDING was never in the blocked-states tuple, and
        pending_exports/total_exports_failed are naturally 0 for a
        session that never recorded anything."""
        rec, facade = _make_recording()
        rec.sessions["exp1"] = _session(state=SessionState.PENDING, modules=["cam1"])
        result = rec.delete_session("exp1", delete_files=False)
        assert result == {"success": True}
        assert "exp1" not in rec.sessions

    def test_deletes_session_files_when_requested(self):
        with tempfile.TemporaryDirectory() as share_root:
            rec, facade = _make_recording()
            facade.get_share_path.return_value = share_root
            session_dir = os.path.join(share_root, "exp1")
            os.makedirs(session_dir)
            with open(os.path.join(session_dir, "data.txt"), "w") as f:
                f.write("x")
            rec.sessions["exp1"] = _session(state=SessionState.STOPPED)

            result = rec.delete_session("exp1", delete_files=True)

            assert result == {"success": True}
            assert not os.path.isdir(session_dir)

    def test_refuses_when_exports_still_pending(self):
        """A session with files that never confirmed landing on the share must
        not be silently deletable — that's the only record an operator has
        that data may be missing."""
        rec, _facade = _make_recording()
        rec.sessions["exp1"] = _session(state=SessionState.STOPPED, pending_exports=2)

        result = rec.delete_session("exp1", delete_files=False)

        assert result["export_warning"] is True
        assert "exp1" in rec.sessions

    def test_refuses_when_exports_permanently_failed(self):
        rec, _facade = _make_recording()
        rec.sessions["exp1"] = _session(
            state=SessionState.STOPPED, total_exports_failed=1,
            export_failed_modules=["cam1"],
        )

        result = rec.delete_session("exp1", delete_files=False)

        assert result["export_warning"] is True
        assert result["export_failed_modules"] == ["cam1"]
        assert "exp1" in rec.sessions

    def test_deletable_once_a_failed_export_is_retried_successfully(self):
        """roadmap A5: total_exports_failed is a lifetime counter (it also
        counts non-final failures that were later retried), so on its own it
        must not block a delete forever once every export has landed."""
        rec, _facade = _make_recording()
        rec.sessions["exp1"] = _session(state=SessionState.STOPPED)
        rec.module_export_update("cam1", "exp1/20260803/cam1", "pending")
        rec.module_export_update("cam1", "exp1/20260803/cam1", "failed", final=True)
        assert rec.delete_session("exp1", delete_files=False)["export_warning"] is True

        # Operator hits "retry failed exports"; the re-export lands.
        rec.module_export_update("cam1", "exp1/20260803/cam1", "pending")
        rec.module_export_update("cam1", "exp1/20260803/cam1", "complete")

        assert rec.sessions["exp1"].total_exports_failed == 1
        assert rec.delete_session("exp1", delete_files=False) == {"success": True}

    def test_transient_failure_that_retried_ok_does_not_block(self):
        rec, _facade = _make_recording()
        rec.sessions["exp1"] = _session(state=SessionState.STOPPED)
        rec.module_export_update("cam1", "exp1/20260803/cam1", "pending")
        rec.module_export_update("cam1", "exp1/20260803/cam1", "failed", final=False)
        rec.module_export_update("cam1", "exp1/20260803/cam1", "complete")

        assert rec.delete_session("exp1", delete_files=False) == {"success": True}

    def test_other_modules_success_does_not_clear_a_failed_module(self):
        rec, _facade = _make_recording()
        rec.sessions["exp1"] = _session(state=SessionState.STOPPED)
        rec.module_export_update("cam1", "exp1/20260803/cam1", "pending")
        rec.module_export_update("cam1", "exp1/20260803/cam1", "failed", final=True)
        rec.module_export_update("cam2", "exp1/20260803/cam2", "pending")
        rec.module_export_update("cam2", "exp1/20260803/cam2", "complete")

        result = rec.delete_session("exp1", delete_files=False)

        assert result["export_warning"] is True
        assert result["export_failed_modules"] == ["cam1"]

    def test_force_deletes_despite_unresolved_exports(self):
        rec, _facade = _make_recording()
        rec.sessions["exp1"] = _session(state=SessionState.STOPPED, pending_exports=2)

        result = rec.delete_session("exp1", delete_files=False, force=True)

        assert result == {"success": True}
        assert "exp1" not in rec.sessions


class TestClearEndedSessions:
    def test_removes_stopped_and_error_sessions_only(self):
        rec, _facade = _make_recording()
        rec.sessions["stopped"] = _session(
            session_name="stopped", state=SessionState.STOPPED
        )
        rec.sessions["errored"] = _session(
            session_name="errored", state=SessionState.ERROR
        )
        rec.sessions["active"] = _session(
            session_name="active", state=SessionState.ACTIVE
        )

        result = rec.clear_ended_sessions()

        assert result == {"cleared": 2, "skipped": 0, "skipped_sessions": []}
        assert list(rec.sessions.keys()) == ["active"]

    def test_pending_session_not_swept_up_as_ended(self):
        """A PENDING session hasn't ended, it hasn't started -- "Clear all
        ended" must never silently discard a session an operator was about
        to start. Regression: PENDING was briefly missing from the
        "not ended" exclusion list alongside ACTIVE/SCHEDULED."""
        rec, _facade = _make_recording()
        rec.sessions["stopped"] = _session(session_name="stopped", state=SessionState.STOPPED)
        rec.sessions["pending"] = _session(session_name="pending", state=SessionState.PENDING)

        result = rec.clear_ended_sessions()

        assert result == {"cleared": 1, "skipped": 0, "skipped_sessions": []}
        assert list(rec.sessions.keys()) == ["pending"]

    def test_skips_sessions_with_unresolved_exports(self):
        rec, _facade = _make_recording()
        rec.sessions["clean"] = _session(session_name="clean", state=SessionState.STOPPED)
        rec.sessions["stuck"] = _session(
            session_name="stuck", state=SessionState.STOPPED, pending_exports=1
        )

        result = rec.clear_ended_sessions()

        assert result == {"cleared": 1, "skipped": 1, "skipped_sessions": ["stuck"]}
        assert list(rec.sessions.keys()) == ["stuck"]

    def test_force_clears_sessions_with_unresolved_exports_too(self):
        rec, _facade = _make_recording()
        rec.sessions["stuck"] = _session(
            session_name="stuck", state=SessionState.STOPPED, pending_exports=1
        )

        result = rec.clear_ended_sessions(force=True)

        assert result == {"cleared": 1, "skipped": 0, "skipped_sessions": []}
        assert rec.sessions == {}


class TestStopSession:
    def test_unknown_session_is_a_no_op(self):
        rec, facade = _make_recording()
        rec.stop_session("ghost")
        facade.send_command.assert_not_called()

    def test_already_stopped_is_a_no_op(self):
        rec, facade = _make_recording()
        rec.sessions["exp1"] = _session(state=SessionState.STOPPED)
        rec.stop_session("exp1")
        facade.send_command.assert_not_called()

    def test_sends_stop_only_to_modules_actually_recording(self):
        rec, facade = _make_recording()
        rec.sessions["exp1"] = _session(modules=["cam1", "cam2"])
        facade.is_module_recording.side_effect = lambda m: m == "cam1"

        rec.stop_session("exp1")

        session = rec.sessions["exp1"]
        assert session.module_stop_states == {"cam1": "stopping", "cam2": "stopped"}
        facade.send_command.assert_called_once_with("cam1", "stop_recording", {})


class TestAddModuleToSession:
    def test_unknown_session_returns_error(self):
        rec, _facade = _make_recording()
        result = rec.add_module_to_session("ghost", "cam1")
        assert result["success"] is False

    def test_inactive_session_rejected(self):
        rec, _facade = _make_recording()
        rec.sessions["exp1"] = _session(state=SessionState.SCHEDULED)
        result = rec.add_module_to_session("exp1", "cam1")
        assert result["success"] is False

    def test_module_already_in_session_rejected(self):
        rec, _facade = _make_recording()
        rec.sessions["exp1"] = _session(modules=["cam1"])
        result = rec.add_module_to_session("exp1", "cam1")
        assert result["success"] is False

    def test_module_busy_in_another_session_rejected(self):
        rec, _facade = _make_recording()
        rec.sessions["exp1"] = _session(session_name="exp1", modules=["cam1"])
        rec.sessions["exp2"] = _session(session_name="exp2", modules=["cam2"])
        result = rec.add_module_to_session("exp2", "cam1")
        assert result["success"] is False

    def test_success_adds_module_and_sends_start(self):
        rec, facade = _make_recording()
        rec.sessions["exp1"] = _session(modules=["cam1"])
        result = rec.add_module_to_session("exp1", "cam2")

        assert result == {"success": True}
        session = rec.sessions["exp1"]
        assert "cam2" in session.modules
        assert session.module_stop_states["cam2"] == "recording"
        facade.send_command.assert_any_call(
            "cam2", "start_recording", {"duration": 0, "session_name": "exp1"}
        )
        facade.send_command.assert_any_call(
            "cam2", "report_recording_state", {"session_name": "exp1"}
        )
        facade.update_sessions.assert_called_once_with(rec.sessions)

    def test_recovers_error_session_when_broken_module_confirmed_stopped(self):
        rec, facade = _make_recording()
        rec.sessions["exp1"] = _session(
            state=SessionState.ERROR,
            modules=["cam1"],
            module_stop_states={"cam1": "recording"},
        )
        facade.is_module_recording.return_value = False  # cam1 is the broken module

        result = rec.add_module_to_session("exp1", "cam2")

        assert result == {"success": True}
        session = rec.sessions["exp1"]
        assert session.state == SessionState.ACTIVE
        assert session.module_stop_states["cam1"] == "stopped"


class TestModuleStopped:
    def test_confirms_stop_and_checks_completion(self):
        rec, facade = _make_recording()
        rec.sessions["exp1"] = _session(
            modules=["cam1"], module_stop_states={"cam1": "stopping"}
        )

        rec.module_stopped("cam1")

        session = rec.sessions["exp1"]
        assert session.module_stop_states["cam1"] == "stopped"
        assert session.state == SessionState.STOPPED
        facade.update_sessions.assert_called()

    def test_unrelated_module_is_ignored(self):
        rec, facade = _make_recording()
        rec.sessions["exp1"] = _session(
            modules=["cam1"], module_stop_states={"cam1": "recording"}
        )
        rec.module_stopped("cam_unrelated")
        facade.update_sessions.assert_not_called()


class TestModuleOffline:
    def test_no_session_for_module_is_a_no_op(self):
        rec, facade = _make_recording()
        rec.module_offline("cam1")
        facade.update_sessions.assert_not_called()

    def test_marks_session_errored(self):
        rec, _facade = _make_recording()
        rec.sessions["exp1"] = _session(modules=["cam1"])
        rec.module_offline("cam1")
        session = rec.sessions["exp1"]
        assert session.state == SessionState.ERROR
        assert "cam1" in session.error_message

    def test_scheduled_session_not_yet_started_is_a_no_op(self):
        # Regression: a module merely listed on a dormant SCHEDULED session
        # (hours before its window opens) going offline must not fault the
        # session -- module_back_online() would then "recover" it by
        # starting a real recording outside the schedule (found live
        # 2026-08-27, habitat DailyAudio session).
        rec, facade = _make_recording()
        rec.sessions["exp1"] = _session(state=SessionState.SCHEDULED, modules=["cam1"])
        rec.module_offline("cam1")
        session = rec.sessions["exp1"]
        assert session.state == SessionState.SCHEDULED
        assert session.error_message == ""
        facade.update_sessions.assert_not_called()

    def test_pending_session_is_a_no_op(self):
        rec, facade = _make_recording()
        rec.sessions["exp1"] = _session(state=SessionState.PENDING, modules=["cam1"])
        rec.module_offline("cam1")
        session = rec.sessions["exp1"]
        assert session.state == SessionState.PENDING
        facade.update_sessions.assert_not_called()

    def test_already_errored_session_stays_errored_and_updates_message(self):
        rec, facade = _make_recording()
        rec.sessions["exp1"] = _session(
            state=SessionState.ERROR, modules=["cam1", "cam2"],
            error_message="cam2 is offline",
        )
        rec.module_offline("cam1")
        session = rec.sessions["exp1"]
        assert session.state == SessionState.ERROR
        assert "cam1" in session.error_message
        facade.update_sessions.assert_called_once()


class TestReportModuleFault:
    def test_no_session_for_module_is_a_no_op(self):
        rec, facade = _make_recording()
        rec.report_module_fault("cam1", "recording_start_failed: disk full")
        facade.update_sessions.assert_not_called()

    def test_marks_session_errored_with_module_and_message(self):
        rec, facade = _make_recording()
        rec.sessions["exp1"] = _session(modules=["cam1"])
        rec.report_module_fault("cam1", "recording_start_failed: disk full")
        session = rec.sessions["exp1"]
        assert session.state == SessionState.ERROR
        assert "cam1" in session.error_message
        assert "recording_start_failed" in session.error_message
        facade.update_sessions.assert_called_once()

    def test_already_recording_is_benign_not_a_fault(self):
        """A module that kept recording through a controller restart replies
        'Already recording' to the recovery start_recording — it's doing what
        we want, so it must not error the session (16× at once after a
        habitat-scale restart previously wedged the session in ERROR)."""
        rec, facade = _make_recording()
        rec.sessions["exp1"] = _session(modules=["cam1"])
        rec.report_module_fault("cam1", "recording_start_failed: Already recording")
        session = rec.sessions["exp1"]
        assert session.state == SessionState.ACTIVE
        assert not session.error_message
        facade.update_sessions.assert_not_called()

    def test_unattended_session_records_fault_but_stays_active(self):
        rec, facade = _make_recording()
        rec.sessions["exp1"] = _session(modules=["cam1"], unattended=True)
        rec.report_module_fault("cam1", "recording_start_failed: disk full")
        session = rec.sessions["exp1"]
        assert session.state == SessionState.ACTIVE
        assert "cam1" in session.error_message
        assert "recording_start_failed" in session.error_message

    def test_stopped_session_is_a_no_op(self):
        rec, facade = _make_recording()
        rec.sessions["exp1"] = _session(state=SessionState.STOPPED, modules=["cam1"])
        rec.report_module_fault("cam1", "recording_stop_failed: boom")
        facade.update_sessions.assert_not_called()


class TestExportIntegrityFault:
    FAULT = {"filename": "exp1_cam1_(0_20261214-100000).ts",
             "session": "exp1", "kind": "readback_mismatch", "attempts": 3,
             "message": "the copy on the share did not match 3 times"}

    def test_stopped_session_gets_the_fault_recorded_not_its_state(self):
        rec, facade = _make_recording()
        rec._log_session_event = MagicMock()
        rec.sessions["exp1"] = _session(state=SessionState.STOPPED, modules=["cam1"])
        rec.report_export_integrity_fault("cam1", dict(self.FAULT))
        s = rec.sessions["exp1"]
        assert s.state == SessionState.STOPPED
        assert "did not match" in s.error_message and s.error_time
        rec._log_session_event.assert_called_once()
        assert rec._log_session_event.call_args.args[:2] == ("exp1", "FAULT")
        facade.send_alert.assert_called_once()
        assert "cam1" in facade.send_alert.call_args.kwargs["key"]

    def test_unknown_session_still_alerts(self):
        rec, facade = _make_recording()
        rec._log_session_event = MagicMock()
        rec.report_export_integrity_fault("cam1", dict(self.FAULT, session="gone"))
        rec._log_session_event.assert_not_called()
        facade.update_sessions.assert_not_called()
        facade.send_alert.assert_called_once()


class TestRetryFailedExports:
    def test_unknown_session_returns_error(self):
        rec, _facade = _make_recording()
        result = rec.retry_failed_exports("nope")
        assert result["result"] == "error"

    def test_no_failed_exports_returns_error(self):
        rec, _facade = _make_recording()
        rec.sessions["exp1"] = _session(
            modules=["cam1"], module_export_states={"cam1": "complete"}
        )
        result = rec.retry_failed_exports("exp1")
        assert result["result"] == "error"

    def test_routes_through_enqueue_export_not_send_command_directly(self):
        """Sending start_export directly (the original implementation) let a
        retry race a concurrently-dispatched real export to the same module,
        producing a spurious export_failed for the loser -- confirmed live,
        see the CLAUDE.md entry for 2026-08-20. Routing through
        facade.enqueue_export() instead means a retry is subject to
        export_queue.py's own active/dedup tracking like any other
        export_ready signal, so it can never double-dispatch."""
        rec, facade = _make_recording()
        rec.sessions["exp1"] = _session(
            modules=["cam1", "cam2"],
            start_time="20260820-101500",
            module_export_states={"cam1": "failed", "cam2": "complete"},
        )
        result = rec.retry_failed_exports("exp1")
        assert result["result"] == "success"
        facade.enqueue_export.assert_called_once_with("cam1", "exp1/20260820/cam1")
        facade.send_command.assert_not_called()


class TestDeleteSessions:
    def test_mix_of_deletable_blocked_and_running(self):
        rec, _facade = _make_recording()
        rec.sessions["a"] = _session(session_name="a", state=SessionState.STOPPED)
        rec.sessions["b"] = _session(session_name="b", state=SessionState.STOPPED)
        rec.sessions["b"].pending_exports = 1
        rec.sessions["c"] = _session(session_name="c", state=SessionState.ACTIVE)
        result = rec.delete_sessions(["a", "b", "c", "nope", "a"], delete_files=False)
        assert result["deleted"] == ["a"]
        assert result["skipped_sessions"] == ["b"]
        assert {e["name"] for e in result["errors"]} == {"c", "nope"}
        assert set(rec.sessions) == {"b", "c"}

    def test_force_deletes_the_export_blocked_ones(self):
        rec, _facade = _make_recording()
        rec.sessions["b"] = _session(session_name="b", state=SessionState.STOPPED)
        rec.sessions["b"].pending_exports = 1
        result = rec.delete_sessions(["b"], delete_files=False, force=True)
        assert result["deleted"] == ["b"] and "b" not in rec.sessions


class TestResolvePendingExports:
    def _stopped(self, rec, pending=1):
        rec.sessions["exp1"] = _session(state=SessionState.STOPPED, modules=["cam1"])
        rec.sessions["exp1"].pending_exports = pending
        rec.sessions["exp1"].export_stall_alerted = True

    def test_clears_a_stale_count_and_logs_it(self):
        rec, facade = _make_recording()
        facade.get_export_queue.return_value = {"active": [], "queued": [], "rerun": []}
        self._stopped(rec, pending=2)
        rec._log_session_event = MagicMock()
        result = rec.resolve_pending_exports("exp1")
        assert result == {"result": "success", "resolved": 2}
        assert rec.sessions["exp1"].pending_exports == 0
        assert rec.sessions["exp1"].export_stall_alerted is False
        msg = rec._log_session_event.call_args.args[2]
        assert "2 unconfirmed export(s) marked resolved" in msg

    def test_refused_while_something_is_exporting_for_it(self):
        rec, facade = _make_recording()
        facade.get_export_queue.return_value = {
            "active": [{"module_id": "cam1", "session": "exp1"}], "queued": [], "rerun": []}
        self._stopped(rec)
        result = rec.resolve_pending_exports("exp1")
        assert result["result"] == "error" and "Still exporting" in result["error"]
        assert rec.sessions["exp1"].pending_exports == 1

    def test_another_sessions_export_does_not_block_it(self):
        rec, facade = _make_recording()
        facade.get_export_queue.return_value = {
            "active": [{"module_id": "cam1", "session": "other"}], "queued": [], "rerun": []}
        self._stopped(rec)
        rec._log_session_event = MagicMock()
        assert rec.resolve_pending_exports("exp1")["result"] == "success"

    def test_only_stopped_sessions_with_a_count(self):
        rec, facade = _make_recording()
        facade.get_export_queue.return_value = {}
        rec.sessions["live"] = _session(session_name="live", state=SessionState.ACTIVE)
        rec.sessions["live"].pending_exports = 1
        assert rec.resolve_pending_exports("live")["result"] == "error"
        self._stopped(rec, pending=0)
        assert rec.resolve_pending_exports("exp1")["result"] == "error"
        assert rec.resolve_pending_exports("nope")["result"] == "error"


class TestPollRecordingState:
    """_poll_recording_state() -- the periodic (5-min) step that asks every
    module in every non-STOPPED session to report its local
    pending/to_export/exported summary, giving the Recordings page live
    visibility into a session that's still running."""

    def test_sends_report_recording_state_to_every_module_in_active_session(self):
        rec, facade = _make_recording()
        rec.sessions["exp1"] = _session(
            state=SessionState.ACTIVE, modules=["cam1", "cam2"]
        )
        rec._poll_recording_state()
        facade.send_command.assert_any_call(
            "cam1", "report_recording_state", {"session_name": "exp1"}
        )
        facade.send_command.assert_any_call(
            "cam2", "report_recording_state", {"session_name": "exp1"}
        )

    def test_scheduled_session_also_polled(self):
        rec, facade = _make_recording()
        rec.sessions["exp1"] = _session(
            state=SessionState.SCHEDULED, modules=["cam1"]
        )
        rec._poll_recording_state()
        facade.send_command.assert_any_call(
            "cam1", "report_recording_state", {"session_name": "exp1"}
        )

    def test_stopped_session_not_polled(self):
        rec, facade = _make_recording()
        rec.sessions["exp1"] = _session(
            state=SessionState.STOPPED, modules=["cam1"]
        )
        rec._poll_recording_state()
        facade.send_command.assert_not_called()

    def test_send_command_exception_for_one_module_does_not_block_others(self):
        rec, facade = _make_recording()
        rec.sessions["exp1"] = _session(
            state=SessionState.ACTIVE, modules=["cam1", "cam2"]
        )
        facade.send_command.side_effect = [Exception("boom"), None]
        rec._poll_recording_state()  # must not raise
        assert facade.send_command.call_count == 2


class TestRequestRecordingStateRefresh:
    def test_unknown_session_returns_error(self):
        rec, _facade = _make_recording()
        result = rec.request_recording_state_refresh("nope")
        assert result["result"] == "error"

    def test_sends_report_recording_state_to_every_member_module(self):
        rec, facade = _make_recording()
        rec.sessions["exp1"] = _session(modules=["cam1", "cam2"])
        result = rec.request_recording_state_refresh("exp1")
        assert result["result"] == "success"
        facade.send_command.assert_any_call(
            "cam1", "report_recording_state", {"session_name": "exp1"}
        )
        facade.send_command.assert_any_call(
            "cam2", "report_recording_state", {"session_name": "exp1"}
        )


class TestModuleBackOnline:
    def test_resumes_recording_for_errored_session(self):
        rec, facade = _make_recording()
        rec.sessions["exp1"] = _session(
            state=SessionState.ERROR,
            modules=["cam1"],
            module_stop_states={"cam1": "unknown"},
            error_message="Not recording: cam1",
            error_time="20260827-054711",
        )
        facade.is_module_recording.return_value = False

        rec.module_back_online("cam1")

        session = rec.sessions["exp1"]
        assert session.state == SessionState.ACTIVE
        assert session.module_stop_states["cam1"] == "recording"
        # the fault marker must clear on recovery, not linger as a stale badge
        assert session.error_message == ""
        assert session.error_time is None
        facade.send_command.assert_any_call(
            "cam1", "start_recording", {"duration": 0, "session_name": "exp1"}
        )
        facade.send_command.assert_any_call(
            "cam1", "report_recording_state", {"session_name": "exp1"}
        )

    def test_already_tracking_module_is_a_no_op(self):
        rec, facade = _make_recording()
        rec.sessions["exp1"] = _session(
            state=SessionState.ACTIVE,
            modules=["cam1"],
            module_stop_states={"cam1": "recording"},
        )
        facade.is_module_recording.return_value = True

        rec.module_back_online("cam1")

        facade.send_command.assert_not_called()


class TestModuleExportUpdate:
    def test_complete_increments_counter(self):
        rec, facade = _make_recording()
        rec.sessions["exp1"] = _session()

        rec.module_export_update("cam1", "exp1/20260803/cam1", "complete")

        assert rec.sessions["exp1"].total_exports_complete == 1
        facade.update_sessions.assert_called_once_with(rec.sessions)

    def test_failed_increments_failure_counter(self):
        rec, _facade = _make_recording()
        rec.sessions["exp1"] = _session()

        rec.module_export_update("cam1", "exp1/20260803/cam1", "failed")

        assert rec.sessions["exp1"].total_exports_failed == 1

    def test_unknown_session_prefix_is_ignored(self):
        rec, facade = _make_recording()
        rec.module_export_update("cam1", "ghost_session/20260803/cam1", "complete")
        facade.update_sessions.assert_not_called()

    def test_pending_increments_and_complete_decrements(self):
        rec, _facade = _make_recording()
        rec.sessions["exp1"] = _session()

        rec.module_export_update("cam1", "exp1/20260803/cam1", "pending")
        assert rec.sessions["exp1"].pending_exports == 1

        rec.module_export_update("cam1", "exp1/20260803/cam1", "complete")
        assert rec.sessions["exp1"].pending_exports == 0

    def test_final_failure_decrements_pending(self):
        rec, _facade = _make_recording()
        rec.sessions["exp1"] = _session()

        rec.module_export_update("cam1", "exp1/20260803/cam1", "pending")
        rec.module_export_update("cam1", "exp1/20260803/cam1", "failed", final=True)

        assert rec.sessions["exp1"].pending_exports == 0

    def test_retrying_failure_leaves_pending_outstanding(self):
        rec, _facade = _make_recording()
        rec.sessions["exp1"] = _session()

        rec.module_export_update("cam1", "exp1/20260803/cam1", "pending")
        rec.module_export_update("cam1", "exp1/20260803/cam1", "failed", final=False)

        assert rec.sessions["exp1"].pending_exports == 1

    def test_pending_never_goes_negative(self):
        rec, _facade = _make_recording()
        rec.sessions["exp1"] = _session()
        rec.module_export_update("cam1", "exp1/20260803/cam1", "complete")
        assert rec.sessions["exp1"].pending_exports == 0

    def test_recovery_logged_when_pending_clears_after_stall_alert(self):
        rec, _facade = _make_recording()
        rec.sessions["exp1"] = _session(
            state=SessionState.STOPPED, pending_exports=1, export_stall_alerted=True,
        )
        with patch.object(rec, "_log_session_event") as mock_log:
            rec.module_export_update("cam1", "exp1/20260803/cam1", "complete")

        assert rec.sessions["exp1"].export_stall_alerted is False
        assert any(c.args[1] == "RECOVERY" for c in mock_log.call_args_list)


class TestCheckExportStallAfterStop:
    def test_alerts_when_stopped_session_has_pending_exports_past_threshold(self):
        rec, facade = _make_recording(recording={"export_stall_after_stop_mins": 15})
        rec.sessions["exp1"] = _session(
            state=SessionState.STOPPED,
            pending_exports=2,
            stopped_epoch=time.time() - 20 * 60,
        )
        rec._check_export_stall_after_stop()

        assert rec.sessions["exp1"].export_stall_alerted is True
        facade.send_alert.assert_called_once()
        assert facade.send_alert.call_args.kwargs["severity"] == "warning"

    def test_no_alert_before_threshold_elapsed(self):
        rec, facade = _make_recording(recording={"export_stall_after_stop_mins": 15})
        rec.sessions["exp1"] = _session(
            state=SessionState.STOPPED,
            pending_exports=2,
            stopped_epoch=time.time() - 5 * 60,
        )
        rec._check_export_stall_after_stop()

        assert rec.sessions["exp1"].export_stall_alerted is False
        facade.send_alert.assert_not_called()

    def test_no_alert_when_nothing_pending(self):
        rec, facade = _make_recording()
        rec.sessions["exp1"] = _session(
            state=SessionState.STOPPED,
            pending_exports=0,
            stopped_epoch=time.time() - 60 * 60,
        )
        rec._check_export_stall_after_stop()
        facade.send_alert.assert_not_called()

    def test_does_not_realert_once_already_flagged(self):
        rec, facade = _make_recording(recording={"export_stall_after_stop_mins": 15})
        rec.sessions["exp1"] = _session(
            state=SessionState.STOPPED,
            pending_exports=2,
            stopped_epoch=time.time() - 60 * 60,
            export_stall_alerted=True,
        )
        rec._check_export_stall_after_stop()
        facade.send_alert.assert_not_called()

    def test_active_sessions_are_not_considered(self):
        rec, facade = _make_recording(recording={"export_stall_after_stop_mins": 15})
        rec.sessions["exp1"] = _session(
            state=SessionState.ACTIVE,
            pending_exports=5,
            stopped_epoch=time.time() - 60 * 60,
        )
        rec._check_export_stall_after_stop()
        facade.send_alert.assert_not_called()


class TestCheckAllStopped:
    def test_transitions_to_stopped_when_nothing_still_stopping(self):
        rec, facade = _make_recording()
        rec.sessions["exp1"] = _session(module_stop_states={"cam1": "stopped"})
        rec._check_all_stopped("exp1")
        assert rec.sessions["exp1"].state == SessionState.STOPPED
        facade.update_sessions.assert_called_once_with(rec.sessions)

    def test_stays_active_while_a_module_is_still_stopping(self):
        rec, facade = _make_recording()
        rec.sessions["exp1"] = _session(module_stop_states={"cam1": "stopping"})
        rec._check_all_stopped("exp1")
        assert rec.sessions["exp1"].state == SessionState.ACTIVE
        facade.update_sessions.assert_not_called()

    def test_returns_to_scheduled_for_daily_sessions(self):
        rec, _facade = _make_recording()
        rec.sessions["exp1"] = _session(
            module_stop_states={"cam1": "stopped"}, scheduled_stopping=True
        )
        rec._check_all_stopped("exp1")
        session = rec.sessions["exp1"]
        assert session.state == SessionState.SCHEDULED
        assert session.scheduled_stopping is False


class TestForceStartScheduledSession:
    def test_unknown_session_returns_error(self):
        rec, _facade = _make_recording()
        result = rec.force_start_scheduled_session("ghost")
        assert result["success"] is False

    def test_non_scheduled_session_rejected(self):
        rec, _facade = _make_recording()
        rec.sessions["exp1"] = _session(scheduled=False)
        result = rec.force_start_scheduled_session("exp1")
        assert result["success"] is False

    def test_already_active_rejected(self):
        rec, _facade = _make_recording()
        rec.sessions["exp1"] = _session(scheduled=True, state=SessionState.ACTIVE)
        result = rec.force_start_scheduled_session("exp1")
        assert result["success"] is False

    def test_stopped_session_rejected(self):
        rec, _facade = _make_recording()
        rec.sessions["exp1"] = _session(scheduled=True, state=SessionState.STOPPED)
        result = rec.force_start_scheduled_session("exp1")
        assert result["success"] is False

    def test_success_when_start_scheduled_session_activates_it(self):
        rec, _facade = _make_recording()
        rec.sessions["exp1"] = _session(scheduled=True, state=SessionState.SCHEDULED)
        rec._start_scheduled_session = lambda name, today: setattr(
            rec.sessions[name], "state", SessionState.ACTIVE
        )
        result = rec.force_start_scheduled_session("exp1")
        assert result == {"success": True}


# ---------------------------------------------------------------------------
# Tier C: filesystem-touching helpers -- real tmp paths, no hardcoded /var or /home
# ---------------------------------------------------------------------------

class TestUnattendedSession:
    """Unattended (long-term) sessions self-heal instead of parking in ERROR,
    and fold per-fault alerts into a daily digest."""

    def _faulted_session(self, unattended: bool):
        # module_back_online is patched out so these exercise
        # _check_session_recording_liveness' own fault/recovery logic in
        # isolation (module_back_online has its own optimistic state flipping,
        # covered by TestModuleBackOnline).
        rec, facade = _make_recording()
        rec.sessions["exp1"] = _session(
            state=SessionState.ACTIVE, modules=["cam1"],
            module_stop_states={"cam1": "recording"}, unattended=unattended,
        )
        facade.is_module_recording.return_value = False
        rec.module_back_online = MagicMock()
        return rec, facade

    def _run(self, rec, n=2):
        for _ in range(n):  # n strikes
            rec._check_session_recording_liveness("exp1", rec.sessions["exp1"])

    def test_normal_session_goes_error_on_not_recording(self):
        rec, _f = self._faulted_session(unattended=False)
        self._run(rec)
        s = rec.sessions["exp1"]
        assert s.state == SessionState.ERROR
        assert s.error_message == "Not recording: cam1"
        rec.module_back_online.assert_called_with("cam1")

    def test_unattended_session_stays_active_but_records_fault(self):
        rec, _f = self._faulted_session(unattended=True)
        self._run(rec)
        s = rec.sessions["exp1"]
        assert s.state == SessionState.ACTIVE          # never terminal-ERROR
        assert s.error_message == "Not recording: cam1"  # still recorded for the badge
        assert s.error_time is not None
        rec.module_back_online.assert_called_with("cam1")  # still self-heals

    def test_unattended_fault_goes_to_digest_not_immediate_alert(self):
        rec, facade = self._faulted_session(unattended=True)
        self._run(rec)
        facade.send_alert.assert_not_called()
        assert rec._unattended_fault_digest == {"exp1": {"cam1": 1}}

    def test_unattended_session_recovers_and_clears_fault(self):
        rec, facade = self._faulted_session(unattended=True)
        self._run(rec)
        assert rec.sessions["exp1"].error_message  # faulted
        facade.is_module_recording.return_value = True
        rec._check_session_recording_liveness("exp1", rec.sessions["exp1"])
        s = rec.sessions["exp1"]
        assert s.state == SessionState.ACTIVE
        assert s.error_message == ""
        assert s.error_time is None

    def test_flush_digest_emits_one_summary_alert_then_clears(self):
        rec, facade = _make_recording()
        rec._unattended_fault_digest = {"exp1": {"cam1": 3, "cam2": 1}}
        rec._flush_unattended_digest(force=True)
        facade.send_alert.assert_called_once()
        msg = facade.send_alert.call_args.kwargs["message"]
        assert "self-healed 4" in msg
        assert "cam1 ×3" in msg
        assert rec._unattended_fault_digest == {}

    def test_flush_digest_noop_before_interval(self):
        rec, facade = _make_recording()
        rec._unattended_fault_digest = {"exp1": {"cam1": 1}}
        rec._unattended_digest_flushed_at = time.time()  # just flushed
        rec._flush_unattended_digest(force=False)
        facade.send_alert.assert_not_called()
        assert rec._unattended_fault_digest == {"exp1": {"cam1": 1}}

    def test_load_keeps_unattended_active_session_active(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            sessions_file = os.path.join(tmpdir, "sessions.json")
            rec, _f = _make_recording(sessions_file=sessions_file)
            rec.sessions["exp1"] = _session(
                state=SessionState.ACTIVE, modules=["cam1"], unattended=True,
            )
            rec._save_sessions()
            with patch("src.controller.recording.threading.Thread"):
                rec2 = Recording()
            s = rec2.sessions["exp1"]
            assert s.state == SessionState.ACTIVE
            assert s.error_message == "Controller restarted during active session"


class TestCheckPtpSync:
    """_check_ptp_sync is the recording-START gate — its own key
    (recording.ptp_start_gate_us, default 50 us), deliberately tighter than
    ptp_threshold_us (the mid-recording degraded warning)."""

    def _health(self, ptp4l_ns, phc2sys_ns=0):
        return {
            "status": "online", "last_heartbeat": time.time(),
            "ptp4l_offset_ns": ptp4l_ns, "phc2sys_offset_ns": phc2sys_ns,
        }

    def test_passes_when_all_offsets_under_default_gate(self):
        rec, facade = _make_recording()  # no config -> gate defaults to 50 us
        facade.get_module_health.return_value = self._health(2_000, 1_500)  # 2 / 1.5 us
        assert rec._check_ptp_sync(["camera_a"])["ok"] is True

    def test_fails_when_ptp4l_offset_exceeds_gate(self):
        rec, facade = _make_recording()
        facade.get_module_health.return_value = self._health(80_000)  # 80 us > 50
        result = rec._check_ptp_sync(["camera_a"])
        assert result["ok"] is False
        assert "start gate" in result["failures"][0]["reason"]

    def test_fails_when_phc2sys_offset_exceeds_gate(self):
        rec, facade = _make_recording()
        facade.get_module_health.return_value = self._health(1_000, 90_000)  # ptp4l ok, phc2sys 90 us
        result = rec._check_ptp_sync(["camera_a"])
        assert result["ok"] is False
        assert "phc2sys" in result["failures"][0]["reason"]

    def test_uses_configured_start_gate(self):
        rec, facade = _make_recording(recording={"ptp_start_gate_us": 200.0})
        facade.get_module_health.return_value = self._health(120_000)  # 120 us < 200
        assert rec._check_ptp_sync(["camera_a"])["ok"] is True

    def test_start_gate_is_independent_of_ptp_threshold_us(self):
        # A loose degraded-warning threshold must NOT loosen the start gate.
        rec, facade = _make_recording(
            recording={"ptp_start_gate_us": 50.0, "ptp_threshold_us": 5000.0}
        )
        facade.get_module_health.return_value = self._health(100_000)  # 100 us
        assert rec._check_ptp_sync(["camera_a"])["ok"] is False


class TestCheckShareWritable:
    def test_writable_share_returns_none(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            rec, facade = _make_recording()
            del rec._check_share_writable  # restore the real method for this test
            facade.get_share_path.return_value = tmpdir
            assert rec._check_share_writable() is None

    def test_unwritable_path_returns_error_string(self):
        rec, facade = _make_recording()
        del rec._check_share_writable
        facade.get_share_path.return_value = "/no/such/path/at/all"
        error = rec._check_share_writable()
        assert error is not None
        assert "not writable" in error


class TestCheckNasSpace:
    def test_reachable_share_reports_free_space(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            rec, facade = _make_recording()
            facade.get_share_path.return_value = tmpdir
            result = rec._check_nas_space()
            assert result["ok"] is True
            assert 0 <= result["free_pct"] <= 100

    def test_unreachable_share_reports_error(self):
        rec, facade = _make_recording()
        facade.get_share_path.return_value = "/no/such/path/at/all"
        result = rec._check_nas_space()
        assert result["ok"] is False
        assert "error" in result


class TestSessionPersistence:
    def test_save_then_load_round_trips_session_data(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            sessions_file = os.path.join(tmpdir, "sessions.json")
            rec, _facade = _make_recording(sessions_file=sessions_file)
            rec.sessions["exp1"] = _session(
                state=SessionState.STOPPED, modules=["cam1"]
            )
            rec._save_sessions()

            with open(sessions_file) as f:
                saved = json.load(f)
            assert saved["exp1"]["session_name"] == "exp1"

            with patch("src.controller.recording.threading.Thread"):
                rec2 = Recording()
            assert rec2.sessions["exp1"].state == SessionState.STOPPED

    def test_active_session_recovered_as_error_on_load(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            sessions_file = os.path.join(tmpdir, "sessions.json")
            rec, _facade = _make_recording(sessions_file=sessions_file)
            rec.sessions["exp1"] = _session(
                state=SessionState.ACTIVE, modules=["cam1"]
            )
            rec._save_sessions()

            with patch("src.controller.recording.threading.Thread"):
                rec2 = Recording()

            session = rec2.sessions["exp1"]
            assert session.state == SessionState.ERROR
            assert session.error_message == (
                "Controller restarted during active session"
            )
            assert session.module_stop_states == {"cam1": "unknown"}

    def test_framesync_verdict_fields_round_trip(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            sessions_file = os.path.join(tmpdir, "sessions.json")
            rec, _facade = _make_recording(sessions_file=sessions_file)
            rec.sessions["exp1"] = _session(
                state=SessionState.STOPPED,
                framesync_verdict={"status": "amber", "reasons": ["cam1: ptp"]},
                day_verdicts={
                    "20260901": {"status": "green"},
                    "20260902": {"status": "amber"},
                },
            )
            rec._save_sessions()

            with patch("src.controller.recording.threading.Thread"):
                rec2 = Recording()
            s = rec2.sessions["exp1"]
            assert s.framesync_verdict == {"status": "amber", "reasons": ["cam1: ptp"]}
            assert s.day_verdicts["20260901"]["status"] == "green"
            assert s.day_verdicts["20260902"]["status"] == "amber"

    def test_old_sessions_json_without_verdict_keys_still_loads(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            sessions_file = os.path.join(tmpdir, "sessions.json")
            with open(sessions_file, "w") as f:
                json.dump({"exp1": {
                    "session_name": "exp1", "target": "camera",
                    "state": "stopped", "modules": ["cam1"],
                }}, f)
            with patch("src.controller.recording.threading.Thread"):
                rec = Recording()
            recording_module.SESSIONS_FILE = sessions_file
            rec._load_sessions()
            s = rec.sessions["exp1"]
            assert s.framesync_verdict is None
            assert s.day_verdicts == {}

    def test_pre_a5_sessions_json_keeps_delete_guard_for_failed_modules(self):
        """A session saved before export_failed_modules existed must not
        become silently deletable on upgrade: seed it from any module whose
        last export state was a failure."""
        with tempfile.TemporaryDirectory() as tmpdir:
            sessions_file = os.path.join(tmpdir, "sessions.json")
            with open(sessions_file, "w") as f:
                json.dump({
                    "exp1": {
                        "session_name": "exp1", "target": "camera",
                        "state": "stopped", "modules": ["cam1", "cam2"],
                        "total_exports_failed": 3,
                        "module_export_states": {"cam1": "failed", "cam2": "complete"},
                    },
                    "exp2": {
                        "session_name": "exp2", "target": "camera",
                        "state": "stopped", "modules": ["cam1"],
                        "total_exports_failed": 1,
                        "module_export_states": {"cam1": "complete"},
                    },
                }, f)
            with patch("src.controller.recording.threading.Thread"):
                rec = Recording()
            recording_module.SESSIONS_FILE = sessions_file
            rec._load_sessions()
            assert rec.sessions["exp1"].export_failed_modules == ["cam1"]
            assert rec.sessions["exp2"].export_failed_modules == []


class TestApplyFramesyncVerdict:
    def _rec(self):
        rec, facade = _make_recording()
        rec._log_session_event = MagicMock()
        rec._save_sessions = MagicMock()
        return rec, facade

    def test_plain_session_stores_verdict_and_pushes(self):
        rec, facade = self._rec()
        rec.sessions["exp1"] = _session(state=SessionState.STOPPED)
        rec._framesync_inflight.add(("exp1", "__session__"))

        rec.apply_framesync_verdict(
            "exp1", "session", None,
            {"status": "green", "reasons": []}, "exp1/framesync_report.json")

        v = rec.sessions["exp1"].framesync_verdict
        assert v["status"] == "green"
        assert v["report_rel"] == "exp1/framesync_report.json"
        assert ("exp1", "__session__") not in rec._framesync_inflight
        facade.update_sessions.assert_called()
        rec._save_sessions.assert_called()

    def test_habitat_day_stores_and_rolls_up_worst_of(self):
        rec, _facade = self._rec()
        rec.sessions["hab"] = _session(state=SessionState.ACTIVE)

        rec.apply_framesync_verdict("hab", "day", "20260901",
                                    {"status": "green"}, None)
        rec.apply_framesync_verdict("hab", "day", "20260902",
                                    {"status": "amber"}, None)

        s = rec.sessions["hab"]
        assert set(s.day_verdicts) == {"20260901", "20260902"}
        assert s.framesync_verdict["status"] == "amber"        # worst-of
        assert s.framesync_verdict["green_days"] == 1
        assert s.framesync_verdict["total_days"] == 2
        assert s.framesync_verdict["latest"]["date_dir"] == "20260902"

    def test_unknown_session_is_a_noop(self):
        rec, facade = self._rec()
        rec._framesync_inflight.add(("gone", "__session__"))
        rec.apply_framesync_verdict("gone", "session", None, {"status": "green"}, None)
        assert ("gone", "__session__") not in rec._framesync_inflight
        facade.update_sessions.assert_not_called()

    def test_green_verdict_raises_no_alert(self):
        rec, facade = self._rec()
        rec.sessions["exp1"] = _session(state=SessionState.STOPPED)
        rec.apply_framesync_verdict("exp1", "session", None,
                                    {"status": "green", "reasons": []}, None)
        facade.send_alert.assert_not_called()

    def test_amber_verdict_alerts_warning_with_reason_and_hint(self):
        rec, facade = self._rec()
        rec.sessions["exp1"] = _session(state=SessionState.STOPPED)
        rec.apply_framesync_verdict("exp1", "session", None, {
            "status": "amber",
            "reasons": ["ai camera: 0.42% dropped frames",
                        "ai camera: unstable capture rate (gap CV 0.064)"],
        }, None)
        facade.send_alert.assert_called_once()
        kw = facade.send_alert.call_args.kwargs
        assert kw["severity"] == "warning"
        assert "0.42% dropped frames" in kw["message"]
        assert "infer_every_n" in kw["message"]         # remediation hint
        assert kw["key"] == "framesync_exp1_session"

    def test_red_verdict_alerts_error(self):
        rec, facade = self._rec()
        rec.sessions["exp1"] = _session(state=SessionState.STOPPED)
        rec.apply_framesync_verdict("exp1", "session", None, {
            "status": "red", "reasons": ["cam vs ai: detrended p95 250 µs"],
        }, None)
        assert facade.send_alert.call_args.kwargs["severity"] == "error"
        assert "phc2sys" in facade.send_alert.call_args.kwargs["message"]

    def test_amber_suppressed_when_notify_disabled(self):
        rec, facade = _make_recording(teams={"notify_framesync": False})
        rec._log_session_event = MagicMock()
        rec._save_sessions = MagicMock()
        rec.sessions["exp1"] = _session(state=SessionState.STOPPED)
        rec.apply_framesync_verdict(
            "exp1", "session", None,
            {"status": "amber", "reasons": ["x: 1% dropped frames"]}, None)
        facade.send_alert.assert_not_called()

    def test_amber_on_unattended_folds_into_digest(self):
        rec, facade = self._rec()
        rec.sessions["exp1"] = _session(state=SessionState.STOPPED)
        rec.sessions["exp1"].unattended = True
        rec.apply_framesync_verdict(
            "exp1", "session", None,
            {"status": "amber", "reasons": ["x: 1% dropped frames"]}, None)
        facade.send_alert.assert_not_called()
        assert rec._unattended_fault_digest.get("exp1", {}).get("framesync") == 1


class TestFramesyncRemediation:
    def test_drop_reason_gets_load_hint(self):
        h = recording_module._framesync_remediation(["ai camera: 0.4% dropped frames"])
        assert "infer_every_n" in h and "fps" in h

    def test_ptp_reason_gets_timing_hint(self):
        h = recording_module._framesync_remediation(["a vs b: detrended p95 300 µs"])
        assert "phc2sys" in h and "hop" in h

    def test_unknown_reason_gets_generic(self):
        h = recording_module._framesync_remediation(["something odd"])
        assert "checklist" in h.lower()

    def test_rollup_all_skipped_days_is_skipped(self):
        assert Recording._rollup_day_verdicts(
            {"20260901": {"status": "skipped"}, "20260902": {"status": "skipped"}}
        )["status"] == "skipped"

    def test_rollup_only_looks_at_recent_days(self):
        dv = {f"202609{d:02d}": {"status": "green"} for d in range(1, 12)}
        dv["20260901"] = {"status": "red"}          # old red, outside the window
        out = Recording._rollup_day_verdicts(dv)
        assert out["status"] == "green"
        assert out["total_days"] == 11


class TestCheckFramesyncValidation:
    """_check_framesync_validation() -- the auto-trigger from _monitor_sessions."""

    def _rec(self, tmpdir):
        rec, facade = _make_recording()
        rec._get_share_root = lambda: tmpdir
        rec._log_session_event = MagicMock()
        rec._save_sessions = MagicMock()
        facade.get_config.return_value = {}
        facade.submit_framesync_check = MagicMock()
        return rec, facade

    @staticmethod
    def _make_day(share, session, day, *, camera=True):
        d = os.path.join(share, session, day)
        os.makedirs(d, exist_ok=True)
        if camera:
            cam = os.path.join(d, "camera_a")
            os.makedirs(cam, exist_ok=True)
            with open(os.path.join(cam, "v_timestamps.csv"), "w") as f:
                f.write("frame_id,timestamp_ns\n0,1\n")
        return d

    def test_plain_stopped_session_all_exports_confirmed_fires_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            rec, facade = self._rec(tmp)
            self._make_day(tmp, "exp1", "20260903")
            rec.sessions["exp1"] = _session(
                state=SessionState.STOPPED, pending_exports=0)

            rec._check_framesync_validation()
            facade.submit_framesync_check.assert_called_once()
            spec = facade.submit_framesync_check.call_args[0][0]
            assert spec["scope"] == "session" and spec["session_name"] == "exp1"

            # already in flight -> not resubmitted
            facade.submit_framesync_check.reset_mock()
            rec._check_framesync_validation()
            facade.submit_framesync_check.assert_not_called()

    def test_plain_session_not_fired_while_exports_pending(self):
        with tempfile.TemporaryDirectory() as tmp:
            rec, facade = self._rec(tmp)
            self._make_day(tmp, "exp1", "20260903")
            rec.sessions["exp1"] = _session(
                state=SessionState.STOPPED, pending_exports=2)
            rec._check_framesync_validation()
            facade.submit_framesync_check.assert_not_called()

    def test_plain_session_not_fired_when_active_or_already_verdicted(self):
        with tempfile.TemporaryDirectory() as tmp:
            rec, facade = self._rec(tmp)
            self._make_day(tmp, "exp1", "20260903")
            rec.sessions["a"] = _session(session_name="a", state=SessionState.ACTIVE)
            rec.sessions["b"] = _session(
                session_name="b", state=SessionState.STOPPED, pending_exports=0,
                framesync_verdict={"status": "green"})
            self._make_day(tmp, "a", "20260903")
            self._make_day(tmp, "b", "20260903")
            rec._check_framesync_validation()
            facade.submit_framesync_check.assert_not_called()

    def test_plain_session_with_no_date_dir_is_stored_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            rec, facade = self._rec(tmp)
            os.makedirs(os.path.join(tmp, "exp1"))
            rec.sessions["exp1"] = _session(
                state=SessionState.STOPPED, pending_exports=0)
            rec._check_framesync_validation()
            facade.submit_framesync_check.assert_not_called()
            assert rec.sessions["exp1"].framesync_verdict["status"] == "skipped"

    def test_habitat_fires_for_past_days_only(self):
        from src.controller.recording import recording_plans
        with tempfile.TemporaryDirectory() as tmp:
            rec, facade = self._rec(tmp)
            today = datetime.now(UTC).strftime("%Y%m%d")
            past1, past2 = "20200101", "20200102"
            for day in (past1, past2, today):
                self._make_day(tmp, "hab", day)
            plan = recording_plans.RecordingPlan(
                plan_id="p1", label="p1", modules=["camera_a"])
            rec.sessions["hab"] = _session(
                session_name="hab", state=SessionState.ACTIVE,
                pending_exports=0, plans=[plan])

            rec._check_framesync_validation()
            fired = {c[0][0]["date_dir"]
                     for c in facade.submit_framesync_check.call_args_list}
            assert fired == {past1, past2}          # not today

            # a day already carrying a verdict is skipped
            facade.submit_framesync_check.reset_mock()
            rec._framesync_inflight.clear()
            rec.sessions["hab"].day_verdicts = {past1: {"status": "green"}}
            rec._check_framesync_validation()
            fired = {c[0][0]["date_dir"]
                     for c in facade.submit_framesync_check.call_args_list}
            assert fired == {past2}

    def test_habitat_day_without_cameras_is_stored_skipped(self):
        from src.controller.recording import recording_plans
        with tempfile.TemporaryDirectory() as tmp:
            rec, facade = self._rec(tmp)
            self._make_day(tmp, "hab", "20200101", camera=False)
            plan = recording_plans.RecordingPlan(
                plan_id="p1", label="p1", modules=["m"])
            rec.sessions["hab"] = _session(
                session_name="hab", state=SessionState.ACTIVE,
                pending_exports=0, plans=[plan])
            rec._check_framesync_validation()
            facade.submit_framesync_check.assert_not_called()
            assert rec.sessions["hab"].day_verdicts["20200101"]["status"] == "skipped"


# ---------------------------------------------------------------------------
# Module self-stop for low local disk (roadmap A4)
# ---------------------------------------------------------------------------

_DISK_STOP = {
    "type": "recording_stopped", "status": "success", "recording": False,
    "reason": "disk_critical",
    "detail": "Local disk critically low (8.0% free, 500 MB; minimum 10%)",
    "free_pct": 8.0, "resume_free_pct": 15,
}


def _two_cam_session(**overrides):
    return _session(
        modules=["cam1", "cam2"],
        module_stop_states={"cam1": "recording", "cam2": "recording"},
        **overrides,
    )


class TestModuleSelfStopped:
    def test_is_a_fault_with_the_distinct_reason(self):
        rec, facade = _make_recording()
        rec.sessions["exp1"] = _two_cam_session()

        rec.module_self_stopped("cam1", _DISK_STOP)

        s = rec.sessions["exp1"]
        assert s.state == SessionState.ERROR
        assert "disk_critical" in s.error_message
        assert "8.0% free" in s.error_message
        assert s.module_stop_states["cam1"] == "self_stopped"
        assert s.self_stopped_modules["cam1"]["reason"] == "disk_critical"
        assert s.self_stopped_modules["cam1"]["resume_free_pct"] == 15

    def test_unattended_session_records_it_but_stays_active(self):
        rec, _facade = _make_recording()
        rec.sessions["exp1"] = _two_cam_session(unattended=True)

        rec.module_self_stopped("cam1", _DISK_STOP)

        s = rec.sessions["exp1"]
        assert s.state == SessionState.ACTIVE
        assert "disk_critical" in s.error_message

    def test_ignored_when_an_operator_stop_already_moved_it_on(self):
        rec, facade = _make_recording()
        rec.sessions["exp1"] = _two_cam_session()
        rec.sessions["exp1"].module_stop_states["cam1"] = "stopped"

        rec.module_self_stopped("cam1", _DISK_STOP)

        assert rec.sessions["exp1"].self_stopped_modules == {}
        assert rec.sessions["exp1"].state == SessionState.ACTIVE

    def test_liveness_neither_rearms_it_nor_clears_the_fault(self):
        """The bug A4 exposed: after the module's disk auto-stop, the
        liveness check saw 'should be recording, isn't' and re-issued
        start_recording onto the still-full disk."""
        rec, facade = _make_recording()
        rec.sessions["exp1"] = _two_cam_session()
        rec.module_self_stopped("cam1", _DISK_STOP)
        facade.send_command.reset_mock()
        facade.is_module_recording.side_effect = lambda m: m == "cam2"

        for _ in range(rec._NOT_RECORDING_STRIKES_THRESHOLD + 2):
            rec._check_session_recording_liveness("exp1", rec.sessions["exp1"])

        starts = [c for c in facade.send_command.call_args_list
                  if c[0][1] == "start_recording"]
        assert starts == []
        assert rec.sessions["exp1"].state == SessionState.ERROR

    def test_reconnect_does_not_rearm_it(self):
        rec, facade = _make_recording()
        rec.sessions["exp1"] = _two_cam_session()
        rec.module_self_stopped("cam1", _DISK_STOP)
        facade.send_command.reset_mock()
        facade.is_module_recording.return_value = False

        rec.module_back_online("cam1")

        facade.send_command.assert_not_called()

    def test_resumes_once_heartbeat_disk_passes_the_threshold(self):
        rec, facade = _make_recording()
        rec.sessions["exp1"] = _two_cam_session()
        rec.module_self_stopped("cam1", _DISK_STOP)
        facade.send_command.reset_mock()
        facade.is_module_recording.return_value = False
        s = rec.sessions["exp1"]

        healthy = {"status": "online", "last_heartbeat": time.time(),
                   "ptp4l_offset_ns": 1000, "phc2sys_offset_ns": 1000}
        # 10% free
        facade.get_module_health.return_value = {**healthy, "disk_space": 90}
        rec._resume_self_stopped_modules("exp1", s)
        facade.send_command.assert_not_called()
        assert "cam1" in s.self_stopped_modules

        # 20% free
        facade.get_module_health.return_value = {**healthy, "disk_space": 80}
        rec._resume_self_stopped_modules("exp1", s)

        assert s.self_stopped_modules == {}
        assert s.module_stop_states["cam1"] == "recording"
        assert s.state == SessionState.ACTIVE
        facade.send_command.assert_any_call(
            "cam1", "start_recording", {"duration": 0, "session_name": "exp1"})

    def test_self_stopped_survives_a_sessions_json_round_trip(self):
        rec, _facade = _make_recording()
        rec.sessions["exp1"] = _two_cam_session()
        rec.module_self_stopped("cam1", _DISK_STOP)
        rec._save_sessions()

        rec2, _ = _make_recording(sessions_file=recording_module.SESSIONS_FILE)
        rec2._load_sessions()
        stopped = rec2.sessions["exp1"].self_stopped_modules
        assert stopped["cam1"]["reason"] == "disk_critical"


class TestRecordingHealthSources:
    def test_liveness_recovery_does_not_clear_a_disk_warning(self):
        rec, _facade = _make_recording()
        rec.sessions["exp1"] = _two_cam_session()
        s = rec.sessions["exp1"]

        rec.handle_recording_health_status(
            "cam1", "unhealthy", "Local disk low", "disk")
        rec.handle_recording_health_status("cam1", "unhealthy", "camera silent")
        rec.handle_recording_health_status("cam1", "recovered", None)
        assert s.recording_health_warning is not None

        rec.handle_recording_health_status("cam1", "recovered", None, "disk")
        assert s.recording_health_warning is None

    def test_disk_and_liveness_warnings_alert_separately(self):
        rec, facade = _make_recording(notify_recording_health=True)
        rec._notify_enabled = lambda *a, **k: True
        rec.sessions["exp1"] = _two_cam_session()

        rec.handle_recording_health_status(
            "cam1", "unhealthy", "Local disk low", "disk")
        rec.handle_recording_health_status("cam1", "unhealthy", "camera silent")

        keys = [c.kwargs["key"] for c in facade.send_alert.call_args_list]
        assert keys == ["recording_health_cam1_disk", "recording_health_cam1_liveness"]


# ---------------------------------------------------------------------------
# Desk soak 2026-09-30: offline modules and the timed-stop double-send
# ---------------------------------------------------------------------------

class TestOfflineModuleLiveness:
    def _rec(self):
        rec, facade = _make_recording()
        rec.sessions["exp1"] = _session(
            state=SessionState.ERROR,
            modules=["cam1", "cam2"],
            module_stop_states={"cam1": "recording", "cam2": "recording"},
            error_message="cam1 is offline",
        )
        facade.is_module_online.side_effect = lambda m: m != "cam1"
        facade.is_module_recording.side_effect = lambda m: m == "cam2"
        return rec, facade

    def test_offline_module_is_not_rearmed_into_the_void(self):
        rec, facade = self._rec()
        for _ in range(rec._NOT_RECORDING_STRIKES_THRESHOLD + 2):
            rec._check_session_recording_liveness("exp1", rec.sessions["exp1"])
        starts = [c for c in facade.send_command.call_args_list
                  if c[0][1] == "start_recording"]
        assert starts == []
        facade.notify_module_recording.assert_not_called()

    def test_session_does_not_recover_while_a_module_is_offline(self):
        rec, _facade = self._rec()
        rec._check_session_recording_liveness("exp1", rec.sessions["exp1"])
        s = rec.sessions["exp1"]
        assert s.state == SessionState.ERROR
        assert s.error_message == "cam1 is offline"

    def test_recovers_once_the_module_is_back_and_recording(self):
        rec, facade = self._rec()
        facade.is_module_online.side_effect = lambda m: True
        facade.is_module_recording.side_effect = lambda m: True
        rec._check_session_recording_liveness("exp1", rec.sessions["exp1"])
        assert rec.sessions["exp1"].state == SessionState.ACTIVE


class TestTimedStopSentOnce:
    def test_monitor_does_not_resend_stop_while_stopping(self):
        rec, facade = _make_recording()
        rec.sessions["exp1"] = _session(
            state=SessionState.ACTIVE, modules=["cam1"],
            module_stop_states={"cam1": "recording"},
            timed_stop_at=time.time() - 1,
        )
        rec.stop_session = MagicMock(wraps=rec.stop_session)

        class _Tick(threading.Event):
            """Run the monitor loop for exactly `n` passes."""
            def __init__(self, n):
                super().__init__()
                self.n = n
            def wait(self, timeout=None):
                self.n -= 1
                return self.n < 0

        rec._monitor_sessions(_Tick(3))

        assert rec.stop_session.call_count == 1


# ---------------------------------------------------------------------------
# Session gap record (roadmap A1)
# ---------------------------------------------------------------------------

class TestSessionGapRecord:
    def _rec(self, tmpdir, **session_kw):
        rec, facade = _make_recording()
        facade.get_share_path.return_value = tmpdir
        defaults = dict(state=SessionState.ACTIVE, modules=["cam1", "cam2"],
                        module_stop_states={"cam1": "recording", "cam2": "recording"})
        defaults.update(session_kw)
        rec.sessions["exp1"] = _session(**defaults)
        return rec, facade

    def _file(self, tmpdir):
        with open(os.path.join(tmpdir, "exp1", "session_gaps.json")) as f:
            return json.load(f)

    def test_offline_gap_starts_at_last_heartbeat_and_closes_on_restart(self):
        """Desk soak: the fault was stamped ~1.5 min after the data stopped."""
        with tempfile.TemporaryDirectory() as tmpdir:
            rec, facade = self._rec(tmpdir)
            facade.get_module_health.return_value = {"last_heartbeat": 1_790_000_000.5}

            rec.module_offline("cam1")
            gap = rec.sessions["exp1"].gaps[0]
            assert gap["cause"] == "module_offline"
            assert gap["modules"] == ["cam1"]
            assert gap["start_ns"] == 1_790_000_000_500_000_000
            assert gap["end_ns"] is None

            rec.module_recording_started("cam1")
            doc = self._file(tmpdir)
            assert doc["schema"] == 1 and doc["session_name"] == "exp1"
            assert doc["gaps"][0]["end_ns"] is not None
            assert doc["gaps"][0]["recovered"] is True

    def test_not_recording_gap_starts_when_last_seen_recording(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            rec, facade = self._rec(tmpdir)
            facade.is_module_online.return_value = True
            facade.is_module_recording.side_effect = lambda m: True
            rec._check_session_recording_liveness("exp1", rec.sessions["exp1"])
            last_seen = rec._last_seen_recording_ns[("exp1", "cam1")]

            facade.is_module_recording.side_effect = lambda m: m != "cam1"
            for _ in range(rec._NOT_RECORDING_STRIKES_THRESHOLD):
                rec._check_session_recording_liveness("exp1", rec.sessions["exp1"])

            gaps = [g for g in rec.sessions["exp1"].gaps
                    if g["cause"] == "not_recording"]
            assert len(gaps) == 1
            assert gaps[0]["start_ns"] == last_seen

    def test_fast_reboot_gap_starts_at_last_recording_heartbeat(self):
        """Test D: the mic rebooted inside the offline timeout, so its status
        still read RECORDING until it re-registered and the gap started 27 s
        after the drop. The last heartbeat that reported recording is the
        earlier, evidence-based start."""
        with tempfile.TemporaryDirectory() as tmpdir:
            rec, facade = self._rec(tmpdir)
            facade.is_module_online.return_value = True
            facade.is_module_recording.side_effect = lambda m: True
            hb = time.time() - 40          # last recording heartbeat, 40 s ago
            facade.get_module_health.return_value = {
                "recording": True, "last_heartbeat": hb}
            rec._check_session_recording_liveness("exp1", rec.sessions["exp1"])
            last_seen = rec._last_seen_recording_ns[("exp1", "cam1")]

            facade.get_module_health.return_value = {
                "recording": False, "last_heartbeat": time.time()}
            facade.is_module_recording.side_effect = lambda m: m != "cam1"
            for _ in range(rec._NOT_RECORDING_STRIKES_THRESHOLD):
                rec._check_session_recording_liveness("exp1", rec.sessions["exp1"])

            gap = next(g for g in rec.sessions["exp1"].gaps
                       if g["cause"] == "not_recording")
            assert gap["start_ns"] == int(hb * 1e9)
            assert gap["start_ns"] < last_seen

    def test_flapping_liveness_warning_is_one_gap(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            rec, _facade = self._rec(tmpdir)
            for _ in range(3):
                rec.handle_recording_health_status("cam1", "unhealthy", "silent")
                rec.handle_recording_health_status("cam1", "recovered", None)
            gaps = rec.sessions["exp1"].gaps
            assert len(gaps) == 1
            assert gaps[0]["cause"] == "liveness"
            assert gaps[0]["severity"] == "warning"
            assert gaps[0]["end_ns"] is not None

    def test_low_disk_warning_is_not_a_gap(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            rec, _facade = self._rec(tmpdir)
            rec.handle_recording_health_status("cam1", "unhealthy", "disk low", "disk")
            assert rec.sessions["exp1"].gaps == []

    def test_open_gaps_close_unrecovered_at_session_stop(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            rec, facade = self._rec(tmpdir)
            facade.get_module_health.return_value = {}
            rec.module_offline("cam1")
            rec.sessions["exp1"].module_stop_states = {
                "cam1": "stopped", "cam2": "stopped"}
            rec._full_stopping.add("exp1")
            rec._check_all_stopped("exp1")
            gap = rec.sessions["exp1"].gaps[0]
            assert gap["end_ns"] is not None
            assert gap["recovered"] is False

    def test_self_stop_opens_an_error_gap(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            rec, _facade = self._rec(tmpdir)
            rec.module_self_stopped("cam1", {
                "reason": "disk_critical", "detail": "8% free",
                "resume_free_pct": 15})
            gap = rec.sessions["exp1"].gaps[0]
            assert (gap["cause"], gap["severity"]) == ("self_stopped", "error")

    def test_unwritable_share_never_raises(self):
        rec, facade = _make_recording()
        facade.get_share_path.return_value = "/nonexistent/\0bad"
        rec.sessions["exp1"] = _session(modules=["cam1"],
                                        module_stop_states={"cam1": "recording"})
        facade.get_module_health.return_value = {}
        rec.module_offline("cam1")  # must not raise
        assert rec.sessions["exp1"].gaps[0]["cause"] == "module_offline"

    def test_gaps_survive_a_sessions_json_round_trip(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            rec, facade = self._rec(tmpdir)
            facade.get_module_health.return_value = {}
            rec.module_offline("cam1")
            rec._save_sessions()
            rec2, _ = _make_recording(sessions_file=recording_module.SESSIONS_FILE)
            rec2._load_sessions()
            assert rec2.sessions["exp1"].gaps[0]["cause"] == "module_offline"

    def test_controller_restart_opens_a_gap_for_unknown_modules(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            sessions_file = os.path.join(tmpdir, "sessions.json")
            with open(sessions_file, "w") as f:
                json.dump({"exp1": {
                    "session_name": "exp1", "target": "camera", "state": "active",
                    "modules": ["cam1", "cam2"],
                    "module_stop_states": {"cam1": "recording", "cam2": "recording"},
                }}, f)
            rec, facade = _make_recording(sessions_file=sessions_file)
            facade.get_share_path.return_value = tmpdir
            rec._load_sessions()
            gaps = rec.sessions["exp1"].gaps
            assert len(gaps) == 1
            assert gaps[0]["cause"] == "controller_restart"
            assert gaps[0]["modules"] == ["cam1", "cam2"]

    def test_pause_and_resume_is_one_whole_session_gap(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            rec, _facade = self._rec(tmpdir)
            s = rec.sessions["exp1"]
            rec._pause(s, "disk", "FAULT", "Auto-paused — share low")
            rec._resume(s, "RECOVERY", "Auto-resumed")
            gap = s.gaps[0]
            assert gap["modules"] == ["*"]
            assert (gap["cause"], gap["severity"]) == ("pause_disk", "error")
            assert gap["end_ns"] is not None and gap["recovered"] is True


class TestRearmPtpGate:
    """Desk soak: a module back from a power-loss reboot runs on a stale clock
    until PTP converges; re-arming it then would mis-stamp frames."""

    def _rec(self, health):
        rec, facade = _make_recording()
        rec.sessions["exp1"] = _session(
            state=SessionState.ERROR, modules=["cam1"],
            module_stop_states={"cam1": "stopped"}, error_message="cam1 is offline")
        facade.is_module_recording.return_value = False
        facade.get_module_health.return_value = health
        return rec, facade

    def test_rearm_deferred_until_ptp_reported(self):
        rec, facade = self._rec({"status": "online", "last_heartbeat": time.time(),
                                 "ptp4l_offset_ns": None})
        rec.module_back_online("cam1")
        starts = [c for c in facade.send_command.call_args_list
                  if c[0][1] == "start_recording"]
        assert starts == []
        # Left as meant-to-be-recording so the liveness check retries.
        assert rec.sessions["exp1"].module_stop_states["cam1"] == "recording"

    def test_rearm_proceeds_once_ptp_is_in_gate(self):
        rec, facade = self._rec({"status": "online", "last_heartbeat": time.time(),
                                 "ptp4l_offset_ns": 900, "phc2sys_offset_ns": 400})
        rec.module_back_online("cam1")
        facade.send_command.assert_any_call(
            "cam1", "start_recording", {"duration": 0, "session_name": "exp1"})


class TestGapEscalation:
    """roadmap A1: a gap still open 10 min / 1 h in escalates, so sustained
    silence doesn't alert the same as a 30 s blip."""

    def _rec(self, tmpdir):
        rec, facade = _make_recording()
        facade.get_share_path.return_value = tmpdir
        rec._notify_enabled = lambda *a, **k: True
        rec.sessions["exp1"] = _session(modules=["cam1"],
                                        module_stop_states={"cam1": "recording"})
        return rec, facade

    def _open(self, rec, cause, age_s):
        return rec._open_gap("exp1", ["cam1"], cause, "error", "x",
                             start_ns=time.time_ns() - int(age_s * 1e9))

    def test_escalates_once_per_step(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            rec, facade = self._rec(tmpdir)
            self._open(rec, "module_offline", 11 * 60)
            s = rec.sessions["exp1"]
            rec._escalate_open_gaps("exp1", s)
            rec._escalate_open_gaps("exp1", s)
            assert facade.send_alert.call_count == 1
            assert s.gaps[0]["escalations"] == [600]

            s.gaps[0]["start_ns"] -= int(55 * 60 * 1e9)   # now ~66 min open
            rec._escalate_open_gaps("exp1", s)
            assert facade.send_alert.call_count == 2
            assert s.gaps[0]["escalations"] == [600, 3600]

    def test_several_due_at_once_alerts_only_the_highest(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            rec, facade = self._rec(tmpdir)
            self._open(rec, "not_recording", 2 * 3600)
            rec._escalate_open_gaps("exp1", rec.sessions["exp1"])
            assert facade.send_alert.call_count == 1
            assert facade.send_alert.call_args.kwargs["key"].endswith("_3600")

    def test_closed_young_and_operator_pause_gaps_do_not_escalate(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            rec, facade = self._rec(tmpdir)
            self._open(rec, "liveness", 60)                  # too young
            rec._open_gap("exp1", ["*"], "pause", "warning", "operator",
                          start_ns=time.time_ns() - int(7200 * 1e9))
            closed = self._open(rec, "module_offline", 7200)
            rec._close_gaps("exp1", causes=("module_offline",))
            assert closed["end_ns"] is not None
            rec._escalate_open_gaps("exp1", rec.sessions["exp1"])
            facade.send_alert.assert_not_called()


class TestShareSpaceEvents:
    """Test D (2026-10-03): the share sat below the critical level for 45 min
    with nothing logged or in the session's event log."""

    def _run(self, rec, free_pct):
        rec._check_nas_space = lambda: {"ok": True, "free_pct": free_pct, "free_gb": free_pct * 4.6}
        rec._check_nas_space_periodic()

    def test_transitions_logged_once_each_into_active_sessions(self):
        rec, facade = _make_recording()
        rec.sessions = {"live": _session(session_name="live"),
                        "old": _session(session_name="old", state=SessionState.STOPPED)}
        rec._log_session_event = MagicMock()
        for pct in (40, 2.5, 2.4, 10, 30):
            self._run(rec, pct)
        events = [(c.args[0], c.args[1]) for c in rec._log_session_event.call_args_list]
        assert events == [("live", "FAULT"), ("live", "RECOVERY"), ("live", "RECOVERY")]
        assert all(c.args[0] != "old" for c in rec._log_session_event.call_args_list)

    def test_low_then_critical_is_warning_then_fault(self):
        rec, facade = _make_recording()
        rec.sessions = {"live": _session(session_name="live")}
        rec._log_session_event = MagicMock()
        for pct in (12, 3):
            self._run(rec, pct)
        assert [c.args[1] for c in rec._log_session_event.call_args_list] == ["WARNING", "FAULT"]


# ---------------------------------------------------------------------------
# Session protocols (plans/session-protocol.md): picked at creation, sent
# with every start_recording
# ---------------------------------------------------------------------------

_PROTO = {"version": 1, "name": "tones", "steps": [
    {"at_s": 0.1, "action": "pulse", "params": {"pin": 17, "width_s": 0.05}}]}


def _ttl_facade(facade, scheduled=(17,)):
    facade.get_modules_by_target.return_value = {"ttl_1": {"type": "ttl"}, "cam1": {"type": "camera"}}
    facade.get_module_configs.return_value = {"ttl_1": {"true_config": {
        "ttl": {"pins": {str(p): {"mode": "scheduled"} for p in scheduled}}}}}
    facade.get_protocol.side_effect = lambda n: dict(_PROTO) if n == "tones" else None


class TestSessionProtocol:
    def test_created_with_a_copy_of_the_library_protocol(self):
        rec, facade = _make_recording()
        _ttl_facade(facade)
        r = rec.create_session("exp1", "all", protocol_name="tones")
        assert r["success"] is True
        assert rec.sessions[r["session_name"]].protocol == _PROTO

    def test_new_random_times_each_session(self):
        rec, facade = _make_recording()
        _ttl_facade(facade)
        facade.get_protocol.side_effect = lambda n: {**_PROTO, "seed": 1,
                                                     "seed_mode": "per_session"}
        seeds = set()
        for k in range(6):
            r = rec.create_session(f"exp{k}", "all", protocol_name="tones")
            p = rec.sessions[r["session_name"]].protocol
            assert p["seed_mode"] == "per_session" and isinstance(p["seed"], int)
            seeds.add(p["seed"])
        assert len(seeds) > 1   # 6 draws from a million all equal: never

    def test_fixed_seed_kept(self):
        rec, facade = _make_recording()
        _ttl_facade(facade)
        facade.get_protocol.side_effect = lambda n: {**_PROTO, "seed": 42}
        r = rec.create_session("exp1", "all", protocol_name="tones")
        assert rec.sessions[r["session_name"]].protocol["seed"] == 42

    def test_unknown_protocol_refused(self):
        rec, facade = _make_recording()
        _ttl_facade(facade)
        r = rec.create_session("exp1", "all", protocol_name="nope")
        assert r["success"] is False and "No protocol" in r["error"]
        assert rec.sessions == {}

    def test_refused_naming_the_module_whose_pins_dont_fit(self):
        rec, facade = _make_recording()
        _ttl_facade(facade, scheduled=(2,))
        r = rec.create_session("exp1", "all", protocol_name="tones")
        assert r["success"] is False
        assert "ttl_1" in r["error"] and "pin 17" in r["error"]

    def test_refused_when_no_ttl_module_in_target(self):
        rec, facade = _make_recording()
        _ttl_facade(facade)
        facade.get_modules_by_target.return_value = {"cam1": {"type": "camera"}}
        r = rec.create_session("exp1", "camera", protocol_name="tones")
        assert r["success"] is False and "no TTL module" in r["error"]

    def test_no_protocol_is_the_default_and_sends_nothing_extra(self):
        rec, facade = _make_recording()
        facade.get_modules_by_target.return_value = {"cam1": {}}
        r = rec.create_session("exp1", "camera")
        session = rec.sessions[r["session_name"]]
        assert session.protocol is None
        assert rec._with_protocol(session, {"a": 1}) == {"a": 1}

    def test_start_sends_protocol_and_session_t0(self):
        rec, facade = _make_recording()
        _ttl_facade(facade)
        r = rec.create_session("exp1", "all", protocol_name="tones")
        facade.get_modules_by_target.return_value = {"ttl_1": {"type": "ttl"}, "cam1": {"type": "camera"}}
        facade.is_module_recording.return_value = False
        rec.start_pending_session(r["session_name"])
        calls = [c for c in facade.send_command.call_args_list if c.args[1] == "start_recording"]
        assert calls, "no start_recording sent"
        session = rec.sessions[r["session_name"]]
        for c in calls:
            params = c.args[2]
            assert params["protocol"] == _PROTO
            assert params["protocol_start_at"] == session.recording_start_at == params["start_at"]

    def test_rearm_carries_the_same_t0(self):
        rec, _facade = _make_recording()
        session = _session(protocol=_PROTO, recording_start_at=1234.5)
        params = rec._with_protocol(session, {"duration": 0, "session_name": "exp1"})
        assert params["protocol"] == _PROTO and params["protocol_start_at"] == 1234.5

    def test_longer_than_a_timed_session_warns_but_creates(self):
        rec, facade = _make_recording()
        _ttl_facade(facade)
        long = {**_PROTO, "steps": [{"at_s": 600, "action": "pulse", "params": {"pin": 17, "width_s": 0.05}}]}
        facade.get_protocol.side_effect = lambda n: long
        r = rec.create_session("exp1", "all", duration_minutes=5, protocol_name="tones")
        assert r["success"] is True

    def test_survives_a_save_and_load(self, tmp_path):
        path = str(tmp_path / "sessions.json")
        rec, facade = _make_recording(sessions_file=path)
        _ttl_facade(facade)
        r = rec.create_session("exp1", "all", protocol_name="tones")
        rec2, _ = _make_recording(sessions_file=path)
        rec2._load_sessions()
        assert rec2.sessions[r["session_name"]].protocol == _PROTO


# ---------------------------------------------------------------------------
# Rig check (rig_check.py; plans/rig-expected-hardware.md)
# ---------------------------------------------------------------------------

_SHORT_RIG = {
    "level": "error", "ok": False, "pending": False, "summary": "x",
    "items": [
        {"label": "Shock/motor", "types": ["apa_arduino"], "min": 1,
         "severity": "required", "count": 0, "status": "short",
         "present": [], "faulty": [], "offline": [{"id": "apa_arduino_1",
                                                   "name": "apa_arduino_1"}]},
        {"label": "Microphone", "types": ["microphone"], "min": 1,
         "severity": "optional", "count": 1, "status": "ok",
         "present": [{"id": "microphone_1", "name": "microphone_1"}],
         "faulty": [], "offline": []},
    ],
}


class TestRigCheckOnSessions:
    def test_create_session_records_rig_check_and_warns(self):
        rec, facade = _make_recording()
        rec._log_session_event = MagicMock()
        facade.get_modules_by_target.return_value = {"cam1": {}}
        facade.get_rig_check.return_value = _SHORT_RIG
        result = rec.create_session("exp1", "all")
        assert result["success"] is True
        assert result["rig_warnings"] == [
            "Required — Shock/motor: 0 of 1 (apa_arduino_1 offline)"]
        assert rec.sessions[result["session_name"]].rig_check == _SHORT_RIG
        assert any("Rig check" in c.args[2] and c.args[1] == "WARNING"
                   for c in rec._log_session_event.call_args_list)

    def test_create_session_with_mock_rig_check_is_ignored(self):
        """A facade without a real rig check (e.g. a bare MagicMock) never
        breaks or blocks session creation."""
        rec, facade = _make_recording()
        facade.get_modules_by_target.return_value = {"cam1": {}}
        result = rec.create_session("exp1", "all")
        assert result["success"] is True and result["rig_warnings"] == []
        assert rec.sessions[result["session_name"]].rig_check is None

    def test_scheduled_preflight_alerts_on_rig_shortfall(self):
        rec, facade = _make_recording()
        rec._log_session_event = MagicMock()
        rec._save_sessions = MagicMock()
        rec.sessions["sched"] = _session(
            session_name="sched", target="all", state=SessionState.SCHEDULED,
            scheduled=True, modules=["cam1"])
        facade.get_modules_by_target.return_value = {"cam1": {"status": "READY"}}
        facade.get_rig_check.return_value = _SHORT_RIG
        rec._readiness_checks["sched"] = time.time() - 60
        # Stop just after the pre-flight warnings (NAS below the minimum).
        rec._check_nas_space = lambda: {"ok": True, "free_pct": 1.0, "free_gb": 1}
        rec._start_scheduled_session("sched", "2026-11-20")
        titles = [c.kwargs.get("title", "") for c in facade.send_alert.call_args_list]
        assert any("Rig missing hardware" in t for t in titles)
        msg = next(c.kwargs["message"] for c in facade.send_alert.call_args_list
                   if "Rig missing" in c.kwargs.get("title", ""))
        assert "Shock/motor: 0 of 1" in msg and "Microphone" not in msg
        assert rec.sessions["sched"].rig_check == _SHORT_RIG


class TestEphysSessions:
    """plans/ttl-applications-ephys-sync.md"""

    _WIRING = [{"module_id": "ttl_2904", "name": "Sync box",
                "application": "ephys_sync", "lines": [], "last_verified": None,
                "sync": {"gpio": 26, "role": "sync", "mode": "pseudorandom",
                         "channel": 1, "label": "", "state": "unconfirmed",
                         "confirmed_at": None}}]

    def test_ephys_session_checks_with_condition_and_records_wiring(self):
        rec, facade = _make_recording()
        rec._log_session_event = MagicMock()
        facade.get_modules_by_target.return_value = {"cam1": {}}
        facade.get_rig_check.return_value = {"level": "ok", "items": []}
        facade.get_sync_wiring.return_value = self._WIRING
        result = rec.create_session("exp1", "all", ephys=True)
        facade.get_rig_check.assert_called_with({"ephys"})
        s = rec.sessions[result["session_name"]]
        assert s.ephys is True and s.ephys_wiring == self._WIRING
        assert result["rig_warnings"] == [
            "Sync — Sync box: sync line (GPIO 26 → channel 1) never confirmed on "
            "the acquisition system"]

    def test_plain_session_has_no_wiring(self):
        rec, facade = _make_recording()
        facade.get_modules_by_target.return_value = {"cam1": {}}
        facade.get_rig_check.return_value = {"level": "ok", "items": []}
        result = rec.create_session("exp1", "all")
        facade.get_rig_check.assert_called_with(())
        facade.get_sync_wiring.assert_not_called()
        s = rec.sessions[result["session_name"]]
        assert s.ephys is False and s.ephys_wiring is None

    def test_mark_ephys_uploaded(self):
        rec, facade = _make_recording()
        facade.get_modules_by_target.return_value = {"cam1": {}}
        facade.get_rig_check.return_value = {"level": "ok", "items": []}
        facade.get_sync_wiring.return_value = []
        name = rec.create_session("exp1", "all", ephys=True)["session_name"]
        assert rec.sessions[name].ephys_uploaded_at is None
        assert rec.mark_ephys_uploaded(name) is True
        assert rec.sessions[name].ephys_uploaded_at is not None
        assert rec.mark_ephys_uploaded("nope") is False

    def test_external_sync_neurologger(self):
        """External sync "neurologger": judged with that condition, only the
        Neurologger sync modules' wiring is recorded."""
        rec, facade = _make_recording()
        rec._log_session_event = MagicMock()
        facade.get_modules_by_target.return_value = {"cam1": {}}
        facade.get_rig_check.return_value = {"level": "ok", "items": []}
        facade.get_sync_wiring.return_value = []
        name = rec.create_session("exp1", "all", external_sync="neurologger")["session_name"]
        facade.get_rig_check.assert_called_with({"neurologger"})
        facade.get_sync_wiring.assert_called_with("neurologger_sync")
        s = rec.sessions[name]
        assert s.external_sync == "neurologger" and s.ephys is True

    def test_legacy_ephys_flag_means_open_ephys(self):
        rec, facade = _make_recording()
        facade.get_modules_by_target.return_value = {"cam1": {}}
        facade.get_rig_check.return_value = {"level": "ok", "items": []}
        facade.get_sync_wiring.return_value = []
        name = rec.create_session("exp1", "all", ephys=True)["session_name"]
        assert rec.sessions[name].external_sync == "ephys"
        facade.get_sync_wiring.assert_called_with("ephys_sync")

    def test_unknown_external_sync_refused(self):
        rec, facade = _make_recording()
        facade.get_modules_by_target.return_value = {"cam1": {}}
        result = rec.create_session("exp1", "all", external_sync="telepathy")
        assert result["success"] is False and "external_sync" in result["error"]


class TestQuickSetupStamp:
    """plans/rig-quick-setup.md: the last Quick setup run is copied onto
    the session."""

    _RUN = {"at": 1000.0, "by": "admin", "external_sync": None,
            "modules": {"cam1": {"name": "Top", "type": "camera", "confirmed": True}}}

    def test_session_copies_last_run(self):
        rec, facade = _make_recording()
        facade.get_modules_by_target.return_value = {"cam1": {}}
        facade.get_rig_check.return_value = {"level": "ok", "items": []}
        facade.get_quick_setup.return_value = self._RUN
        name = rec.create_session("exp1", "all")["session_name"]
        assert rec.sessions[name].quick_setup == self._RUN

    def test_never_run_or_failing_is_none(self):
        rec, facade = _make_recording()
        facade.get_modules_by_target.return_value = {"cam1": {}}
        facade.get_rig_check.return_value = {"level": "ok", "items": []}
        facade.get_quick_setup.return_value = None
        name = rec.create_session("exp1", "all")["session_name"]
        assert rec.sessions[name].quick_setup is None
        facade.get_quick_setup.side_effect = RuntimeError("boom")
        name = rec.create_session("exp2", "all")["session_name"]
        assert rec.sessions[name].quick_setup is None
