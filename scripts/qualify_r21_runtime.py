"""Run an actual tiny ONNX inference inside the published image without downloads."""

import sys
import tempfile
from pathlib import Path

import numpy as np
import onnxruntime as ort

from keystone.config import AccelerationConfig
from keystone.ort_runtime import create_onnx_session


def field(number: int, value: bytes | int) -> bytes:
    """Encode the small subset of protobuf used by this Identity model."""
    def varint(n: int) -> bytes:
        result = bytearray()
        while n > 127:
            result.append((n & 127) | 128)
            n >>= 7
        result.append(n)
        return bytes(result)

    if isinstance(value, int):
        return varint(number << 3) + varint(value)
    return varint((number << 3) | 2) + varint(len(value)) + value


def identity_model() -> bytes:
    shape = field(1, field(1, 2))
    tensor_type = field(1, 1) + field(2, shape)
    value_type = field(1, tensor_type)

    def value_info(name: bytes) -> bytes:
        return field(1, name) + field(2, value_type)

    node = field(1, b"input") + field(2, b"output") + field(4, b"Identity")
    graph = field(1, node) + field(2, b"identity") + field(11, value_info(b"input"))
    graph += field(12, value_info(b"output"))
    return field(1, 8) + field(7, graph) + field(8, field(2, 13))


def main() -> None:
    variant = sys.argv[1]
    if variant not in {"cpu", "intel"}:
        raise SystemExit("Expected cpu or intel")
    with tempfile.TemporaryDirectory() as directory:
        model = Path(directory) / "identity.onnx"
        model.write_bytes(identity_model())
        config = AccelerationConfig(provider="cpu" if variant == "cpu" else "openvino", openvino_device="GPU")
        session, _ = create_onnx_session(model, threads=1, acceleration=config, label="r21-qualification")
        data = np.array([1, 2], dtype=np.float32)
        result = session.run(None, {"input": data})[0]
        np.testing.assert_array_equal(result, data)
        assert session.provider == "CPUExecutionProvider"
        if variant == "intel":
            import openvino

            assert openvino.__version__
            assert session.fallback_reason
            print(f"openvino={openvino.__version__} gpu_unavailable_cpu_fallback=true")
        print(f"onnxruntime={ort.__version__} provider={session.provider} inference=ok")


if __name__ == "__main__":
    main()
