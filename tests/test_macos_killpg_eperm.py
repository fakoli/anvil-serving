"""Deterministic tests that macOS EPERM from os.killpg never escapes cleanup."""
from __future__ import annotations

import os
from pathlib import Path
import signal
import subprocess
import sys

import pytest

pytestmark = pytest.mark.skipif(not hasattr(os, "killpg"), reason="POSIX process groups only")


def _eperm_killpg():
    """Return a killpg replacement that actually terminates the child group then raises EPERM."""
    real_killpg = os.killpg
    calls: list[tuple[int, int]] = []

    def fake_killpg(pgid: int, sig: int) -> None:
        calls.append((pgid, sig))
        if sig == 0:
            real_killpg(pgid, sig)
            return
        try:
            real_killpg(pgid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        raise PermissionError(1, "Operation not permitted")

    return fake_killpg, calls


def test_benchmarking_worker_launch_handoff_tolerates_killpg_eperm(tmp_path: Path, monkeypatch):
    from anvil_serving.benchmarking import worker as subject

    fake_killpg, calls = _eperm_killpg()
    monkeypatch.setattr(os, "killpg", fake_killpg)
    monkeypatch.setattr(subject, "_process_start_identity", lambda pid: None)
    monkeypatch.setattr(
        subject.BenchmarkJobStore,
        "status",
        lambda self, run_id: {"state": "queued", "spec": {"ownership_id": "owner-eperm"}},
    )

    def spawn_sleeper(_argv, **kwargs):
        return subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )

    with pytest.raises(subject.BenchmarkJobError) as caught:
        subject.launch_benchmark_job(
            path=str(tmp_path / "bench.db"),
            run_root=str(tmp_path),
            run_id="run-eperm-test",
            popen=spawn_sleeper,
        )
    assert caught.value.code == "worker_launch_failed"
    assert calls and calls[0][1] == signal.SIGKILL


def test_connect_manage_bounded_run_tolerates_killpg_eperm(monkeypatch):
    from anvil_serving.connect import manage as subject

    fake_killpg, calls = _eperm_killpg()
    monkeypatch.setattr(os, "killpg", fake_killpg)
    with pytest.raises(subject.ManageError, match="exceeded its bound"):
        subject._bounded_run(
            (sys.executable, "-c", "import time; time.sleep(30)"),
            timeout=0.05,
            identity=None,
        )
    assert calls and calls[0][1] == signal.SIGKILL


def test_media_memory_guard_supervise_tolerates_killpg_eperm(monkeypatch):
    from anvil_serving.media import memory_guard as subject

    fake_killpg, calls = _eperm_killpg()
    monkeypatch.setattr(os, "killpg", fake_killpg)
    monkeypatch.setattr(subject, "signal_reason", lambda _policy: None)
    monkeypatch.setattr(subject.worker_runtime, "child_environment", lambda _policy: (os.environ.copy(), 0))
    rc = subject.supervise({}, [sys.executable, "-c", "import time; time.sleep(30)"], poll_seconds=0.05)
    assert rc == 74
    assert calls and calls[0][1] == signal.SIGKILL


def test_native_memory_probe_bounded_run_tolerates_killpg_eperm(monkeypatch):
    from anvil_serving import native_memory_probe as subject

    fake_killpg, calls = _eperm_killpg()
    monkeypatch.setattr(os, "killpg", fake_killpg)
    with pytest.raises(subprocess.TimeoutExpired):
        subject._bounded_run(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            capture_output=True,
            text=True,
            timeout=0.05,
        )
    assert calls and calls[0][1] == signal.SIGTERM


def test_native_memory_probe_bounded_run_tolerates_sigkill_eperm(monkeypatch):
    from anvil_serving import native_memory_probe as subject

    real_killpg = os.killpg
    calls: list[tuple[int, int]] = []

    def eperm_both(pgid: int, sig: int) -> None:
        calls.append((pgid, sig))
        if sig == signal.SIGKILL:
            try:
                real_killpg(pgid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(os, "killpg", eperm_both)
    real_communicate = subprocess.Popen.communicate
    communicate_calls = {"count": 0}

    def force_second_timeout(self, input=None, timeout=None):
        communicate_calls["count"] += 1
        if communicate_calls["count"] <= 2:
            raise subprocess.TimeoutExpired(self.args, timeout or 0.05)
        return real_communicate(self, input=input, timeout=timeout)

    monkeypatch.setattr(subprocess.Popen, "communicate", force_second_timeout)
    with pytest.raises(subprocess.TimeoutExpired):
        subject._bounded_run(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            capture_output=True,
            text=True,
            timeout=0.05,
        )
    assert [sig for _, sig in calls] == [signal.SIGTERM, signal.SIGKILL]


def test_propagation_owned_process_terminate_and_kill_tolerate_eperm(monkeypatch):
    from anvil_serving.propagation_pi_acceptance import _OwnedProcess

    fake_killpg, calls = _eperm_killpg()
    monkeypatch.setattr(os, "killpg", fake_killpg)

    proc1 = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True)
    owned1 = _OwnedProcess(proc1)
    owned1.terminate()
    owned1.wait(timeout=5)
    assert any(sig == signal.SIGTERM for _, sig in calls)

    calls.clear()
    proc2 = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True)
    owned2 = _OwnedProcess(proc2)
    owned2.kill()
    owned2.wait(timeout=5)
    assert any(sig == signal.SIGKILL for _, sig in calls)


def test_workbench_project_files_run_tolerates_killpg_eperm(tmp_path: Path, monkeypatch):
    from anvil_serving.observability.dashboard.contracts import ObservatoryError
    from anvil_serving.workbench_app.project_files import ProjectFiles

    fake_killpg, calls = _eperm_killpg()
    monkeypatch.setattr(os, "killpg", fake_killpg)
    pf = ProjectFiles(tmp_path)
    with pytest.raises(ObservatoryError):
        pf._bounded_child(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            deadline=pf.clock() + 0.05,
            allowed=(0,),
        )
    assert calls and calls[0][1] == signal.SIGKILL


def test_workbench_task_sandbox_bounded_command_tolerates_killpg_eperm(tmp_path: Path, monkeypatch):
    from anvil_serving.workbench_app import task_sandbox as subject

    fake_killpg, calls = _eperm_killpg()
    monkeypatch.setattr(os, "killpg", fake_killpg)
    with pytest.raises(TimeoutError):
        subject.bounded_command(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            cwd=tmp_path,
            timeout=0.05,
            limit=4096,
        )
    assert calls and calls[0][1] == signal.SIGKILL
