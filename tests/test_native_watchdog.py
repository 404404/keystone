"""Synthetic native-call stalls. No GPU, driver resets or production data."""

import subprocess
import sys
import threading

from keystone.native_watchdog import NativeCallMonitor
from keystone.ort_runtime import GPU_LOSS_EXIT_CODE, GpuWatchdog


def test_transient_calls_do_not_restart_and_slots_remain_owned():
    now = [0.0]
    stalls = []
    monitor = NativeCallMonitor(
        lambda *args: stalls.append(args), clock=lambda: now[0], autostart=False, grace=5
    )
    with monitor.track("detector", "gpu_inference", 30):
        now[0] = 31
        assert monitor.status("detector")["overdue"]
        monitor.poll()
        assert not stalls
    now[0] = 60
    monitor.poll()
    assert not stalls
    assert monitor.status("detector")["active"] == 0


def test_long_calls_report_once_without_releasing_native_work():
    now = [0.0]
    stalls = []
    monitor = NativeCallMonitor(
        lambda *args: stalls.append(args), clock=lambda: now[0], autostart=False, grace=5
    )
    with monitor.track("detector", "gpu_inference", 30):
        now[0] = 35
        monitor.poll()
        monitor.poll()
        assert stalls == [("detector", "gpu_inference")]
        assert monitor.status("detector")["active"] == 1
    assert monitor.status("detector")["lastStallStage"] == "gpu_inference"


def test_multiple_calls_use_one_observer():
    release = threading.Event()
    entered = threading.Barrier(5)
    monitor = NativeCallMonitor(lambda *_: None)

    def work():
        with monitor.track("detector", "gpu_inference", 30):
            entered.wait(timeout=5)
            release.wait(timeout=5)

    workers = [threading.Thread(target=work) for _ in range(4)]
    for worker in workers:
        worker.start()
    try:
        entered.wait(timeout=5)
        assert monitor.status("detector")["active"] == 4
        assert monitor._thread is not None and monitor._thread.is_alive()
    finally:
        release.set()
        for worker in workers:
            worker.join(timeout=5)
    assert monitor.status("detector")["active"] == 0


def test_native_stall_requests_75_once_and_stop_disarms(tmp_path):
    watchdog = GpuWatchdog()
    exits = []
    watchdog.configure(tmp_path, enabled=True)
    watchdog.handler = exits.append
    watchdog.report_native_stall("detector", "gpu_inference")
    watchdog.report_native_stall("detector", "cpu_fallback_initialization")
    assert exits == [GPU_LOSS_EXIT_CODE]
    assert GPU_LOSS_EXIT_CODE == 75
    other = GpuWatchdog()
    other.configure(tmp_path / "other", enabled=True)
    other.handler = exits.append
    other.begin_stop()
    other.report_native_stall("detector", "gpu_inference")
    assert exits == [75]


def test_a_blocked_native_worker_can_exit_process_without_new_sessions():
    code = """
import os, threading
from keystone.native_watchdog import NativeCallMonitor
from keystone.ort_runtime import GpuWatchdog
w = GpuWatchdog()
w.enabled = True
w.handler = os._exit
m = NativeCallMonitor(w.report_native_stall, grace=0)
with m.track("detector", "gpu_inference", 0.02):
    threading.Event().wait(10)
"""
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, timeout=8)
    assert result.returncode == 75


def test_external_observer_detects_a_native_call_holding_the_gil(tmp_path):
    import os

    code = """
import ctypes
from keystone.native_watchdog import NativeCallMonitor
m = NativeCallMonitor(lambda *_: None, autostart=False, grace=0,
                      external_armed=lambda: True)
with m.track("detector", "gpu_inference", 0.05):
    ctypes.PyDLL(None).sleep(20)
"""
    history = tmp_path / "history"
    env = {
        **os.environ,
        "KEYSTONE_NATIVE_WATCHDOG_DIR": str(tmp_path),
        "KEYSTONE_NATIVE_WATCHDOG_HISTORY": str(history),
    }
    child = subprocess.Popen(
        [sys.executable, "-c", code], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
    )
    try:
        observer = subprocess.run(
            [
                sys.executable,
                "-m",
                "keystone.native_watchdog_process",
                str(child.pid),
                str(tmp_path),
            ],
            env=env,
            capture_output=True,
            timeout=8,
        )
        assert observer.returncode == 75
        import json

        assert len(json.loads((history / "gpu-device-loss.json").read_text())["restarts"]) == 1
        assert child.poll() is None
    finally:
        child.kill()
        child.wait(timeout=5)


def test_external_observer_handles_cleared_and_invalid_deadlines(tmp_path):
    import json

    from keystone.native_watchdog_process import observe

    path = tmp_path / "watchdog.json"
    path.write_text(json.dumps({"deadline": None}))
    alive = iter([True, False])
    assert observe(2, tmp_path, alive=lambda: next(alive), sleep=lambda _: None) == 0
    path.write_text("invalid")
    assert observe(2, tmp_path, alive=lambda: True, sleep=lambda _: None) == 76


def test_consumer_stall_requires_live_reader_and_sustained_no_progress():
    from keystone.aiport_pipeline import consumer_stall_due

    values = dict(now=200, started=10, last_completed=0, reader_frames=5, timeout=180)
    assert consumer_stall_due(**values)
    assert not consumer_stall_due(**{**values, "reader_frames": 0})
    assert not consumer_stall_due(**{**values, "last_completed": 100})
    assert not consumer_stall_due(**{**values, "started": 0})


def test_native_restart_history_coalesces_only_the_same_hang(tmp_path):
    from keystone.gpu_restart_history import record_gpu_restart

    path = tmp_path / "gpu-device-loss.json"
    assert len(record_gpu_restart(path, native=True)) == 1
    assert len(record_gpu_restart(path, native=True)) == 1
    assert len(record_gpu_restart(path)) == 2
    assert path.stat().st_mode & 0o077 == 0


def test_external_observer_status_is_bounded_and_allowlisted(tmp_path, monkeypatch):
    from keystone.native_watchdog import NativeCallMonitor

    monkeypatch.setenv("KEYSTONE_NATIVE_WATCHDOG_DIR", str(tmp_path))
    status = tmp_path / "observer.status"
    assert NativeCallMonitor._external_status() == "unknown"
    status.write_text("degraded\n")
    assert NativeCallMonitor._external_status() == "degraded"
    status.write_text("unexpected" * 20)
    assert NativeCallMonitor._external_status() == "unknown"
    status.unlink()
    status.symlink_to(tmp_path / "missing")
    assert NativeCallMonitor._external_status() == "unknown"
