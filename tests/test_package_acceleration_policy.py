"""Package inference keeps its CPU default and honors explicit per-model overrides."""

from types import SimpleNamespace

import numpy as np
import pytest

from keystone import aiport_package
from keystone.aiport_package import DFinePackageDetector


def test_package_cpu_override_uses_basic_optimization(monkeypatch, tmp_path):
    calls = []

    def session(_path, **kwargs):
        calls.append(kwargs)
        return object(), "OpenVINOExecutionProvider(GPU)"

    monkeypatch.setattr(aiport_package, "create_onnx_session", session)
    accel = SimpleNamespace(enabled=True, provider="openvino", cpu_models=[])
    detector = DFinePackageDetector(model_dir=tmp_path, acceleration=accel)
    detector._create_session(tmp_path / "model.onnx")
    assert calls[0]["basic_optimization"] is True
    assert calls[0]["openvino_require_finite"] is True
    assert calls[0]["openvino_retry_errors"] is True
    assert calls[0]["input_shapes"] == {"pixel_values": [1, 3, 640, 640]}

    accel.cpu_models = ["aiport:package"]
    assert aiport_package.forces_cpu(accel, "aiport:package")
    assert len(calls) == 1


def test_nonfinite_package_output_is_rejected(tmp_path, monkeypatch):
    detector = DFinePackageDetector(model_dir=tmp_path)
    detector._session = SimpleNamespace(run=lambda *_: [np.array([float("nan")]), np.zeros((1, 4))])
    monkeypatch.setattr(aiport_package, "preprocess_dfine_image", lambda _: (np.zeros((1, 3, 640, 640)), 640, 360))
    with pytest.raises(RuntimeError, match="non-finite"):
        detector.detect_raw_sync(b"synthetic")


def test_package_openvino_failure_retries_on_cpu():
    from keystone.ort_runtime import GuardedSession

    def fail(*_args, **_kwargs):
        raise RuntimeError("device lost")

    cpu = SimpleNamespace(run=lambda *_args, **_kwargs: [np.array([1.0])])
    session = GuardedSession(
        SimpleNamespace(run=fail),
        label="aiport:package",
        provider="OpenVINOExecutionProvider(GPU)",
        cpu_fallback=lambda: cpu,
        openvino_require_finite=True,
        openvino_retry_errors=True,
    )
    result = session.run(None, {"pixel_values": np.array([0.0])})
    np.testing.assert_array_equal(result[0], [1.0])
    assert session.provider == "CPUExecutionProvider"
    assert session.fallback_reason
