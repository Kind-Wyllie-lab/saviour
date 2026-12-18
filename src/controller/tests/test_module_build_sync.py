from src.controller import module_build_sync as mbs
from src.controller.module_build_sync import ModuleBuildSync


def _sync(ref="B2"):
    s = ModuleBuildSync()
    s.set_reference(ref)
    return s


def test_unknown_without_a_reference():
    s = ModuleBuildSync()
    s.observe("cam", build="B1")
    assert s.state("cam") == "unknown" and s.due(0) == []


def test_current_behind_and_old_modules():
    s = _sync()
    s.observe("cam", build="B2")
    s.observe("mic", build="B1")
    s.observe("old", build=None)          # module code before version sync
    assert s.state("cam") == "current"
    assert s.state("mic") == "behind" and s.state("old") == "behind"
    assert s.due(0) == ["mic", "old"]


def test_never_a_recording_offline_or_pinned_module():
    s = _sync()
    s.observe("rec", build="B1", recording=True)
    s.observe("pin", build="B1", pinned=True)
    s.observe("off", build="B1")
    s.offline("off")
    assert s.due(0) == []
    assert s.state("pin") == "pinned"
    s.observe("rec", build="B1", recording=False)   # session over
    assert s.due(10) == ["rec"]


def test_update_lands():
    s = _sync()
    s.observe("cam", build="B1")
    s.sent("cam", 0)
    assert s.state("cam", 1) == "updating" and s.due(1) == []
    s.update_result("cam", ok=True, now=5)          # restarting: still in flight
    assert s.state("cam", 5) == "updating"
    s.observe("cam", build="B2", now=30)
    assert s.state("cam", 30) == "current"


def test_retries_then_hourly_and_reset_on_a_new_build():
    s = _sync()
    s.observe("ttl", build="B1")
    t = 0
    for _ in range(mbs.FAST_ATTEMPTS):
        assert s.due(t) == ["ttl"]
        s.sent("ttl", t)
        s.update_result("ttl", ok=False, output="No space left on device", now=t + 1)
        assert s.info("ttl", t + 1)["build_error"] == "No space left on device"
        assert s.due(t + 60) == []                   # 2 min apart
        t += mbs.FAST_RETRY_S
    assert s.due(t) == []                            # now hourly
    assert s.due(s._mods["ttl"].last_attempt + mbs.SLOW_RETRY_S) == ["ttl"]
    s.set_reference("B3")                            # new build: fast again
    assert s.due(t + 1) == ["ttl"]


def test_no_answer_times_out_as_a_failure():
    s = _sync()
    s.observe("cam", build="B1")
    s.sent("cam", 0)
    later = mbs.UPDATE_TIMEOUT_S + 1
    assert s.state("cam", later) == "behind"
    assert "No new build" in s.info("cam", later)["build_error"]


def test_at_most_two_downloads_at_once():
    s = _sync()
    for i in range(5):
        s.observe(f"m{i}", build="B1")
    first = s.due(0)
    assert len(first) == mbs.MAX_PARALLEL
    for mid in first:
        s.sent(mid, 0)
    assert s.due(1) == []
    s.observe(first[0], build="B2", now=40)
    assert len(s.due(41)) == 1


def test_needs_packages_and_the_mixed_list():
    s = _sync()
    s.observe("a", build="B2", missing=["pynwb"])
    s.observe("b", build="B2")
    s.observe("c", build="B1", pinned=True)
    assert s.state("a") == "needs_packages"
    assert "pynwb" in s.info("a")["build_error"]
    assert s.mixed(["a", "b", "c", "zz"]) == ["a", "c"]


def test_reports_build_tells_old_module_code_apart():
    s = _sync()
    s.observe("old", build=None)
    s.observe("new", build="")
    assert not s.reports_build("old") and s.reports_build("new")
    assert not s.reports_build("never-seen")
