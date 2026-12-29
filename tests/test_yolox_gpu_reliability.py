"""Fault-injection tests for YOLOX GPU reliability. No GPU or network required."""

from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from threading import Barrier, Event, Lock
from types import SimpleNamespace

import numpy as np
import pytest
from PIL import Image

import keystone.aiport_detector as detector_module
from keystone import ort_runtime
from keystone.ort_runtime import CPU_EP, OPENVINO_EP, GuardedSession


class Session:
    def __init__(self, run):
        self.run = run

    def get_inputs(self):
        return [SimpleNamespace(name="images")]


def prediction(value=0.0):
    return [np.full((1, 3549, 85), value, dtype=np.float32)]


def image_bytes():
    buf = BytesIO()
    Image.new("RGB", (64, 36)).save(buf, format="JPEG")
    return buf.getvalue()


def make_detector(tmp_path, monkeypatch, gpu_run, cpu_run=None):
    created = []

    def factory(_path, **options):
        def cpu_factory():
            created.append("cpu")
            return Session(cpu_run or (lambda *_: prediction()))

        session = GuardedSession(
            Session(gpu_run),
            label="test:yolox-reliability",
            provider=OPENVINO_EP + "(GPU)",
            cpu_fallback=cpu_factory if options.get("openvino_require_finite") else None,
            openvino_require_finite=options.get("openvino_require_finite", False),
            openvino_retry_errors=options.get("openvino_retry_errors", False),
            **(
                {"output_validator": options["output_validator"]}
                if "output_validator" in options
                else {}
            ),
        )
        return session, session.provider

    monkeypatch.setattr(detector_module, "create_onnx_session", factory)
    (tmp_path / "yolox_tiny.onnx").touch()
    detector = detector_module.YoloxDetector(model_dir=tmp_path, auto_download=False)
    detector._load_sync()
    return detector, created


@pytest.mark.parametrize("bad", ["nan", "positive_inf", "negative_inf", "shape", "dtype", "count"])
def test_gpu_bad_outputs_retry_current_frame(tmp_path, monkeypatch, bad):
    output = prediction()
    if bad in ("nan", "positive_inf", "negative_inf"):
        output[0][0, 0, 0] = {"nan": np.nan, "positive_inf": np.inf, "negative_inf": -np.inf}[bad]
    elif bad == "shape":
        output = [np.zeros((1, 3, 85), dtype=np.float32)]
    elif bad == "dtype":
        output = [np.zeros((1, 3549, 85), dtype=np.int32)]
    else:
        output = []
    detector, created = make_detector(tmp_path, monkeypatch, lambda *_: output)
    assert detector._detect_sync(image_bytes()) == []  # a valid CPU empty detection
    assert created == ["cpu"]
    assert detector.active_provider == CPU_EP


def test_gpu_exception_and_failed_cpu_retry_are_not_empty_detection(tmp_path, monkeypatch):
    def fail_gpu(*_):
        raise RuntimeError("GPU device lost")

    def fail_cpu(*_):
        raise RuntimeError("CPU execution failed")

    detector, created = make_detector(tmp_path, monkeypatch, fail_gpu, fail_cpu)
    with pytest.raises(RuntimeError, match="CPU execution failed"):
        detector._detect_sync(image_bytes())
    assert created == ["cpu"]


def test_input_error_does_not_switch_backend(tmp_path, monkeypatch):
    def invalid_input(*_):
        raise ValueError("invalid input shape")

    detector, created = make_detector(tmp_path, monkeypatch, invalid_input)
    with pytest.raises(ValueError, match="invalid input shape"):
        detector._detect_sync(image_bytes())
    assert created == []


@pytest.mark.parametrize("workers", [1, 2, 3, 4])
def test_concurrent_failures_create_one_cpu_session(tmp_path, monkeypatch, workers):
    barrier = Barrier(workers)
    lock = Lock()
    retries = []

    def fail_gpu(*_):
        barrier.wait(timeout=5)
        raise RuntimeError("GPU execution failed")

    def cpu(_names, feeds):
        with lock:
            retries.append(id(feeds))
        return prediction()

    detector, created = make_detector(tmp_path, monkeypatch, fail_gpu, cpu)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(detector._detect_sync, [image_bytes()] * workers))
    assert results == [[]] * workers
    assert created == ["cpu"]
    assert len(retries) == workers


def test_inflight_gpu_result_is_not_published_after_switch(tmp_path, monkeypatch):
    entered, release = Event(), Event()
    calls = []

    def gpu(_names, feeds):
        if feeds["images"][0, 0, 0, 0] == 1:
            entered.set()
            assert release.wait(5)
            return [np.array([1])]
        raise RuntimeError("GPU failed")

    session = GuardedSession(
        Session(gpu),
        label="test:stale",
        provider=OPENVINO_EP + "(GPU)",
        cpu_fallback=lambda: Session(lambda *_: calls.append(1) or [np.array([2])]),
        openvino_require_finite=True,
        openvino_retry_errors=True,
        output_validator=lambda _: None,
    )
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(session.run, None, {"images": np.array([[[[1]]]])})
        assert entered.wait(5)
        try:
            second = pool.submit(session.run, None, {"images": np.array([[[[0]]]])})
            assert second.result(timeout=5)[0].item() == 2
        finally:
            release.set()
        assert first.result(timeout=5)[0].item() == 2
    assert len(calls) == 2


def test_obsolete_frame_is_not_retried(tmp_path, monkeypatch):
    def fail_gpu(*_):
        raise RuntimeError("GPU failed")

    detector, created = make_detector(tmp_path, monkeypatch, fail_gpu)
    with pytest.raises(Exception, match="[Ss]tale|[Oo]bsolete|[Ee]xpired"):
        detector._detect_sync(image_bytes(), result_is_current=lambda: False)
    assert created == []


def test_frame_invalidated_during_gpu_failure_is_not_retried(tmp_path, monkeypatch):
    valid = Event()
    valid.set()
    cpu_calls = []

    def fail_gpu(*_):
        valid.clear()
        raise RuntimeError("GPU failure")

    detector, created = make_detector(
        tmp_path, monkeypatch, fail_gpu, lambda *_: cpu_calls.append(1) or prediction()
    )
    with pytest.raises(ort_runtime.StaleInferenceResult):
        detector._detect_sync(image_bytes(), result_is_current=valid.is_set)
    assert created == ["cpu"]
    assert cpu_calls == []


def test_concurrent_device_loss_is_reported_once(tmp_path, monkeypatch):
    barrier = Barrier(4)
    reports = []
    monkeypatch.setattr(ort_runtime.GPU_WATCHDOG, "report", lambda *args: reports.append(args))

    def fail_gpu(*_):
        barrier.wait(timeout=5)
        raise RuntimeError("ZE_RESULT_ERROR_DEVICE_LOST")

    detector, created = make_detector(tmp_path, monkeypatch, fail_gpu)
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(detector._detect_sync, [image_bytes()] * 4))
    assert created == ["cpu"]
    assert len(reports) == 1


def test_failed_cpu_retry_is_recorded(tmp_path, monkeypatch):
    def fail(*_):
        raise RuntimeError("execution failed")

    detector, _ = make_detector(tmp_path, monkeypatch, fail, fail)
    with pytest.raises(RuntimeError):
        detector._detect_sync(image_bytes())
    status = detector._session.reliability_status()
    assert status["cpuRetryFailure"] == 1
    assert status["cpuRetrySuccess"] == 0
    assert detector._session.failures == 1


def test_invalid_cpu_output_is_not_an_empty_detection(tmp_path, monkeypatch):
    def fail(*_):
        raise RuntimeError("GPU failure")

    detector, _ = make_detector(tmp_path, monkeypatch, fail, lambda *_: prediction(np.nan))
    with pytest.raises(ort_runtime.InvalidInferenceOutput, match="non-finite"):
        detector._detect_sync(image_bytes())


def test_cpu_initialization_failure_retries_after_cooldown(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(ort_runtime, "_monotonic", lambda: clock[0])
    attempts = []

    def make_cpu():
        attempts.append(1)
        if len(attempts) == 1:
            raise RuntimeError("temporary allocation failure")
        return Session(lambda *_: prediction())

    def fail_gpu(*_):
        raise RuntimeError("GPU execution failed")

    session = GuardedSession(
        Session(fail_gpu),
        label="test:retry",
        provider=OPENVINO_EP + "(GPU)",
        cpu_fallback=make_cpu,
        output_validator=lambda _: None,
    )
    for _ in range(2):
        with pytest.raises(RuntimeError, match="CPU fallback initialization failed"):
            session.run(None, {})
    assert len(attempts) == 1
    clock[0] += 61
    assert session.run(None, {})[0].shape == (1, 3549, 85)
    assert len(attempts) == 2
    assert session.provider == CPU_EP


def test_cpu_retry_result_is_discarded_if_backend_changes():
    entered, release = Event(), Event()

    def fail_gpu(*_):
        raise RuntimeError("GPU execution failed")

    def slow_cpu(*_):
        entered.set()
        assert release.wait(5)
        return prediction()

    session = GuardedSession(
        Session(fail_gpu),
        label="test:transition",
        provider=OPENVINO_EP + "(GPU)",
        cpu_fallback=lambda: Session(slow_cpu),
        output_validator=lambda _: None,
    )
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(session.run, None, {})
        assert entered.wait(5)
        try:
            with session._lock:
                session._backend = (Session(lambda *_: prediction()), None)
                session.provider = OPENVINO_EP + "(GPU)"
                session._backend_generation += 1
        finally:
            release.set()
        with pytest.raises(ort_runtime.StaleInferenceResult):
            pending.result(timeout=5)


def test_runtime_failure_does_not_expose_exception_text(monkeypatch):
    monkeypatch.setattr(ort_runtime.GPU_WATCHDOG, "report", lambda *_: None)

    def fail(*_):
        raise RuntimeError("sensitive-test-marker")

    session = GuardedSession(
        Session(fail),
        label="test:redaction",
        provider=OPENVINO_EP + "(GPU)",
        cpu_fallback=lambda: Session(fail),
        output_validator=lambda _: None,
    )
    with pytest.raises(RuntimeError):
        session.run(None, {})
    assert "sensitive-test-marker" not in (session.last_error or "")
    assert "sensitive-test-marker" not in (session.fallback_reason or "")


def test_recovery_state_follows_effective_backend_not_historical_count():
    cpu = Session(lambda *_: prediction())
    gpu = Session(lambda *_: prediction())
    cpu_only = GuardedSession(cpu, label="test:cpu", provider=CPU_EP)
    assert cpu_only.reliability_status()["recoveryState"] == "not_requested"

    fallback = GuardedSession(cpu, label="test:init", provider=CPU_EP,
                             requested_provider=OPENVINO_EP + "(GPU)", fallback_reason="GPU unavailable")
    assert fallback.reliability_status()["fallbackCount"] == 0
    assert fallback.reliability_status()["recoveryState"] == "cpu_fallback"

    recoverable = GuardedSession(gpu, label="test:recover", provider="CUDAExecutionProvider",
                                 cpu_fallback=lambda: cpu, accelerated_factory=lambda: gpu,
                                 output_validator=lambda _: None)
    assert recoverable.reliability_status()["recoveryState"] == "active"
    recoverable._validated_switch_to_cpu(gpu, lambda: cpu, "test failure", RuntimeError())
    assert recoverable.reliability_status()["recoveryState"] == "cpu_fallback"
    recoverable._retrying = True
    assert recoverable.reliability_status()["recoveryState"] == "recovering"
    recoverable._finish_gpu_retry(gpu, None)
    status = recoverable.reliability_status()
    assert status["fallbackCount"] == 1
    assert status["recoveryState"] == "active"
    assert status["effectiveProvider"] == "CUDAExecutionProvider"
    assert recoverable.fallback_reason is None


def test_failed_cpu_initialization_reports_backoff(monkeypatch):
    monkeypatch.setattr(ort_runtime.GPU_WATCHDOG, "report", lambda *_: None)

    def fail_gpu(*_):
        raise RuntimeError("GPU failed")

    def fail_cpu():
        raise RuntimeError("CPU initialization failed")

    session = GuardedSession(Session(fail_gpu), label="test:backoff",
                             provider=OPENVINO_EP + "(GPU)", cpu_fallback=fail_cpu,
                             output_validator=lambda _: None)
    with pytest.raises(RuntimeError, match="CPU fallback initialization failed"):
        session.run(None, {})
    status = session.reliability_status()
    assert status["effectiveProvider"] == OPENVINO_EP + "(GPU)"
    assert status["recoveryState"] == "cpu_fallback_backoff"
