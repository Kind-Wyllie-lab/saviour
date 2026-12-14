"""update_saviour reports each stage (result "progress") before the final
"success", so the web UI's update modal can show where every module is."""

import threading
from unittest.mock import MagicMock, patch

from src.modules.variants.dual_camera.dual_camera_module import DualCameraModule

# The module copy update_saviour actually runs in (camera variants import it
# as "modules.module", a second copy of "src.modules.module").
MOD = DualCameraModule.update_saviour.__module__


class _InlineThread:
    def __init__(self, target=None, **_kw):
        self._target = target

    def start(self):
        self._target()


import os

import pytest


@pytest.fixture(autouse=True)
def _work_parent(tmp_path, monkeypatch):
    """Updates unpack under UPDATE_WORK_PARENT; keep them in tmp_path."""
    import sys
    monkeypatch.setattr(sys.modules[MOD], "UPDATE_WORK_PARENT", str(tmp_path))
    return tmp_path


def _module(lock=True, recording=False):
    m = DualCameraModule.__new__(DualCameraModule)
    m.logger = MagicMock()
    m.communication = MagicMock()
    m._take_update_lock = lambda: lock
    m._recording_active = lambda: recording
    return m


def _run(m, total=10_000_000, block=1_000_000):
    def fake_retrieve(url, path, reporthook=None):
        for i in range(total // block + 1):
            reporthook(i, block, total)

    with patch.object(threading, "Thread", _InlineThread), \
         patch("urllib.request.urlretrieve", side_effect=fake_retrieve), \
         patch("zipfile.is_zipfile", return_value=True), \
         patch(f"{MOD}.extract_preserving_permissions"), \
         patch(f"{MOD}.missing_dependencies", return_value=[]), \
         patch(f"{MOD}.subprocess.run"), \
         patch(f"{MOD}.subprocess.Popen"), \
         patch(f"{MOD}.os.listdir", return_value=[]), \
         patch(f"{MOD}.os.makedirs"), \
         patch("shutil.rmtree"), \
         patch("time.sleep"):
        m.update_saviour(controller_url="http://10.0.0.1:5000")
    return [c.args[0] for c in m.communication.send_status.call_args_list]


def test_stages_in_order_then_success():
    sent = _run(_module())
    stages = [s.get("stage") for s in sent if s["result"] == "progress"]
    assert stages[0] == "downloading"
    assert stages[-2:] == ["unpacking", "installing"]
    pcts = [s["pct"] for s in sent if s.get("stage") == "downloading"]
    assert pcts[0] == 0 and pcts[-1] == 100 and pcts == sorted(pcts)
    dl = [s for s in sent if s.get("stage") == "downloading" and s.get("total")]
    assert dl[-1]["total"] == 10_000_000
    assert sent[-1]["result"] == "success"


def test_download_reports_are_throttled():
    # 1 % blocks: every 5 % (or 2 s), not every block
    sent = _run(_module(), total=100_000_000, block=1_000_000)
    dl = [s for s in sent if s.get("stage") == "downloading"]
    assert 15 <= len(dl) <= 25


def test_second_camera_process_reports_sibling_not_success():
    sent = _run(_module(lock=False))
    assert [s["result"] for s in sent] == ["progress"]
    assert sent[0]["stage"] == "sibling"


def test_refused_while_recording():
    m = _module(recording=True)
    out = m.update_saviour(controller_url="http://10.0.0.1:5000")
    assert out["result"] == "error" and "Recording" in out["output"]
    m.communication.send_status.assert_not_called()


def test_abandoned_if_recording_starts_during_download():
    m = _module()
    def fake_retrieve(url, path, reporthook=None):
        m._recording_active = lambda: True        # session started meanwhile
    with patch.object(threading, "Thread", _InlineThread), \
         patch("urllib.request.urlretrieve", side_effect=fake_retrieve), \
         patch("zipfile.is_zipfile", return_value=True), \
         patch(f"{MOD}.subprocess.run") as run, \
         patch(f"{MOD}.subprocess.Popen") as popen:
        m.update_saviour(controller_url="http://10.0.0.1:5000")
    run.assert_not_called()
    popen.assert_not_called()
    last = m.communication.send_status.call_args_list[-1].args[0]
    assert last["result"] == "error" and "abandoned" in last["output"]


def _run_real_dirs(m, fail=False):
    """Like _run, but with real directory handling so the work dir's
    life cycle is visible; returns (sent, dirs seen during the run)."""
    seen = []

    def fake_retrieve(url, path, reporthook=None):
        seen.append(os.path.dirname(path))
        with open(path, "wb") as f:
            f.write(b"zip")

    def fake_extract(zip_path, dest):
        if fail:
            raise OSError(28, "No space left on device")
        os.makedirs(os.path.join(dest, "src"))

    with patch.object(threading, "Thread", _InlineThread), \
         patch("urllib.request.urlretrieve", side_effect=fake_retrieve), \
         patch("zipfile.is_zipfile", return_value=True), \
         patch(f"{MOD}.extract_preserving_permissions", side_effect=fake_extract), \
         patch(f"{MOD}.missing_dependencies", return_value=[]), \
         patch(f"{MOD}.subprocess.run"), \
         patch(f"{MOD}.subprocess.Popen"), \
         patch("time.sleep"):
        m.update_saviour(controller_url="http://10.0.0.1:5000")
    return [c.args[0] for c in m.communication.send_status.call_args_list], seen


@pytest.mark.parametrize("fail", [False, True])
def test_unpacks_on_disk_and_cleans_up(_work_parent, fail):
    # /tmp is a RAM disk (496 MB on a 1 GB Pi): the zip and its contents
    # didn't fit, and the failed attempt kept both.
    sent, seen = _run_real_dirs(_module(), fail=fail)
    assert seen and os.path.dirname(seen[0]) == str(_work_parent)
    assert not os.path.exists(seen[0])           # removed either way
    assert sent[-1]["result"] == ("error" if fail else "success")
    if fail:
        assert "No space" in sent[-1]["output"]
