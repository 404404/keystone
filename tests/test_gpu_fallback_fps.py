"""Regression tests for opt-in inference rate limiting after GPU fallback."""

from types import SimpleNamespace

import pytest

from keystone.aiport_detector import YoloxDetector
from keystone.config import AiPortConfig, load_config
from keystone.inference_policy import FallbackInferenceLimiter
from keystone.ort_runtime import CPU_EP, CUDA_EP, MIGRAPHX_EP, OPENVINO_EP, GuardedSession


def test_limit_is_opt_in(monkeypatch):
    monkeypatch.delenv("KEYSTONE_AIPORT_GPU_FALLBACK_LIMIT_FPS", raising=False)
    assert AiPortConfig().gpu_fallback_limit_fps is False
    monkeypatch.setenv("KEYSTONE_AIPORT_GPU_FALLBACK_LIMIT_FPS", "true")
    assert load_config().aiport.gpu_fallback_limit_fps is True


@pytest.mark.parametrize("fps", [0.1, 0.5, 1.0])
def test_fallback_never_raises_or_limits_low_targets(fps):
    limiter = FallbackInferenceLimiter()
    assert all(limiter.admit(t, fps, True) for t in (0, 200, 400, 800, 1000))


def test_only_fallback_is_limited_without_drift_or_duplicate_frames():
    limiter = FallbackInferenceLimiter()
    assert limiter.admit(0, 2, False)
    assert limiter.admit(600, 2, False)
    assert not limiter.admit(1000, 2, True)
    assert limiter.admit(1600, 2, True)
    assert not limiter.admit(1600, 2, True)
    assert not limiter.admit(2000, 2, True)
    assert limiter.admit(2600, 2, True)
    assert limiter.admit(2800, 2, False)
    assert limiter.admit(3200, 2, False)


@pytest.mark.parametrize(
    ("requested", "device", "cpu_models", "reason", "count", "expected"),
    [
        (CPU_EP, "GPU", [], None, 0, False),
        (CUDA_EP, "GPU", [], "inference failure", 1, True),
        (MIGRAPHX_EP, "GPU", [], "inference failure", 1, True),
        (OPENVINO_EP, "CPU", [], "unavailable", 0, False),
        (OPENVINO_EP, "GPU", ["aiport:yolox_tiny"], "unavailable", 0, False),
        (OPENVINO_EP + "(GPU)", "GPU", [], "unavailable", 0, True),
        (OPENVINO_EP + "(GPU)", "GPU", [], None, 1, True),
    ],
)
def test_only_gpu_fallback_activates_limit(
    tmp_path, requested, device, cpu_models, reason, count, expected
):
    accel = SimpleNamespace(
        enabled=True, provider="openvino", cpu_models=cpu_models, openvino_device=device
    )
    detector = YoloxDetector(model_dir=tmp_path, variant="yolox_tiny", acceleration=accel)
    session = GuardedSession(
        object(),
        label="test",
        provider=CPU_EP,
        requested_provider=requested,
        fallback_reason=reason,
    )
    session._fallback_count = count
    detector._session = session
    assert detector.gpu_fallback_active is expected
    session.provider = OPENVINO_EP + "(GPU)"
    assert not detector.gpu_fallback_active


def test_fallback_clock_discontinuity_and_duplicate_do_not_starve():
    limiter = FallbackInferenceLimiter()
    assert limiter.admit(10_000, 2, True)
    assert not limiter.admit(10_000, 2, True)
    assert not limiter.admit(10_200, 2, True)
    # A recalibrated source clock must not wait for the old epoch to catch up.
    assert limiter.admit(100, 2, True)
    assert not limiter.admit(100, 2, True)
    assert not limiter.admit(900, 2, True)
    assert limiter.admit(1100, 2, True)
    assert not limiter.admit(float("nan"), 2, True)
    assert not limiter.admit(float("inf"), 2, True)
    assert limiter.admit(2100, 2, True)


def test_fallback_cadence_does_not_drift_with_small_frame_jitter():
    limiter = FallbackInferenceLimiter()
    admitted = [t for t in range(0, 20_000, 200) if limiter.admit(t - (1 if t else 0), 2, True)]
    assert len(admitted) == 20
    assert admitted[-1] >= 18_900


@pytest.mark.parametrize(
    ("requested", "device", "cpu_models", "reason", "count"),
    [
        (CPU_EP, "GPU", [], None, 0),
        (OPENVINO_EP + "(CPU)", "CPU", [], "initialization failure", 1),
        (OPENVINO_EP + "(GPU)", "GPU", ["aiport:yolox_tiny"], "initialization failure", 1),
    ],
)
def test_cpu_or_explicit_override_never_enables_gpu_limit(tmp_path, requested, device, cpu_models, reason, count):
    accel = SimpleNamespace(enabled=True, provider="openvino", cpu_models=cpu_models, openvino_device=device)
    detector = YoloxDetector(model_dir=tmp_path, acceleration=accel)
    session = GuardedSession(object(), label="test", provider=CPU_EP, requested_provider=requested,
                             fallback_reason=reason)
    session._fallback_count = count
    detector._session = session
    assert not detector.gpu_fallback_active


def test_reordered_frames_do_not_reset_the_limiter():
    limiter = FallbackInferenceLimiter()
    timestamps = [0, 200, 199, 400, 399, 600, 599, 800, 799, 1000, 999, 1200]
    assert [t for t in timestamps if limiter.admit(t, 2, True)] == [0, 1000]
