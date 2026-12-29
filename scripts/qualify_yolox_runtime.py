"""Isolated YOLOX reliability qualification. Run with a read-only model and no network.

This tool creates synthetic images and optional local FFmpeg inputs under /tmp.
It never reads application configuration or opens a camera connection.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from pathlib import Path
from threading import Barrier, Lock

import numpy as np
from diagnostic_cli import SafeArgumentParser, run_safely
from keystone_perception.model_assets import YOLOX_SHA256
from PIL import Image

from keystone.aiport import build_analyzer_ffmpeg_args
from keystone.aiport_detector import YoloxDetector
from keystone.config import AccelerationConfig
from keystone.ort_runtime import GuardedSession, StaleInferenceResult


def emit(**values):
    print(json.dumps(values, allow_nan=False), flush=True)


def summary(values):
    if not values:
        return None
    return dict(
        n=len(values),
        mean=float(np.mean(values)),
        p50=float(np.percentile(values, 50)),
        p95=float(np.percentile(values, 95)),
        p99=float(np.percentile(values, 99)),
    )


def process_memory():
    result = {}
    for line in Path("/proc/self/smaps_rollup").read_text().splitlines():
        key, _, value = line.partition(":")
        if key in {"Rss", "Pss", "Anonymous", "Private_Dirty"}:
            result[key + "Bytes"] = int(value.split()[0]) * 1024
    result["threads"] = len(list(Path("/proc/self/task").iterdir()))
    result["fds"] = len(list(Path("/proc/self/fd").iterdir()))
    return result


def drm_engines(pid="self"):
    result = {}
    for path in Path(f"/proc/{pid}/fdinfo").glob("*"):
        try:
            text = path.read_text()
        except OSError:
            continue
        client = re.search(r"^drm-client-id:\s*(\d+)", text, re.M)
        if client:
            for key, value in re.findall(r"^(drm-engine-[\w-]+):\s*(\d+)\s*ns", text, re.M):
                result[client[1] + ":" + key] = int(value)
    return result


def frame(width, height, sequence=0):
    y, x = np.indices((height, width))
    pixels = np.stack(
        (
            (x * 3 + y + sequence * 13) % 256,
            (x + y * 2 + sequence * 7) % 256,
            (x // 2 + y * 3) % 256,
        ),
        axis=-1,
    ).astype(np.uint8)
    buf = BytesIO()
    Image.fromarray(pixels).save(buf, "JPEG", quality=90)
    return buf.getvalue()


def detector(model_dir, gpu):
    return YoloxDetector(
        model_dir=model_dir,
        threads=1,
        auto_download=False,
        confidence_threshold=0.55,
        acceleration=AccelerationConfig(
            enabled=True,
            provider="openvino" if gpu else "cpu",
            openvino_device="GPU",
            openvino_precision="FP32",
            openvino_onnx_backend="openvino",
            openvino_cache_dir="/tmp/ov-cache",
        ),
    )


def load_detector(model_dir, gpu):
    obj = detector(model_dir, gpu)
    started = time.monotonic()
    obj._load_sync()
    elapsed = (time.monotonic() - started) * 1000
    if gpu and "GPU" not in obj.active_provider:
        raise RuntimeError("OpenVINO GPU was not activated")
    compiled = getattr(obj._session.wrapped, "_compiled", None)
    properties = {}
    if compiled is not None:
        for key in ("EXECUTION_DEVICES", "INFERENCE_PRECISION_HINT"):
            try:
                properties[key] = str(compiled.get_property(key))
            except RuntimeError:
                properties[key] = "UNKNOWN"
    emit(
        kind="load",
        gpu=gpu,
        milliseconds=elapsed,
        provider=obj.active_provider,
        properties=properties,
        memory=process_memory(),
    )
    return obj


def input_blob(data, size):
    with Image.open(BytesIO(data)) as image:
        image = image.convert("RGB")
    width, height = image.size
    scale = min(size / width, size / height)
    width, height = max(1, round(width * scale)), max(1, round(height * scale))
    canvas = np.full((size, size, 3), 114, dtype=np.float32)
    canvas[:height, :width] = np.asarray(
        image.resize((width, height), Image.Resampling.BILINEAR), dtype=np.float32
    )[:, :, ::-1]
    return np.ascontiguousarray(canvas.transpose(2, 0, 1)[None])


class Injected:
    def __init__(self, original, fault, barrier=None):
        self.original, self.fault, self.barrier = original, fault, barrier

    def run(self, *args, **kwargs):
        if self.barrier:
            self.barrier.wait(timeout=30)
        if self.fault == "exception":
            raise RuntimeError("synthetic GPU execution failure")
        output = self.original.run(*args, **kwargs)
        if self.fault in {"nan", "inf", "negative_inf"}:
            output[0] = output[0].copy()
            output[0][0, 0, 0] = {"nan": np.nan, "inf": np.inf, "negative_inf": -np.inf}[self.fault]
        elif self.fault == "shape":
            output[0] = output[0][:, :1, :]
        elif self.fault == "dtype":
            output[0] = output[0].astype(np.int32)
        return output


def injected_detector(original, fault, workers=1, cpu_factory=None):
    obj = copy.copy(original)
    source, factory = original._session._backend
    count = [0]
    lock = Lock()

    def create_cpu():
        with lock:
            count[0] += 1
        return cpu_factory() if cpu_factory else factory()

    obj._session = GuardedSession(
        Injected(source, fault, Barrier(workers) if workers > 1 else None),
        label="qualification:injected",
        provider=original.active_provider,
        cpu_fallback=create_cpu,
        output_validator=original._session._output_validator,
        openvino_require_finite=True,
        openvino_retry_errors=True,
    )
    return obj, count


def qualify(model_dir):
    sample = frame(640, 360)
    cpu = load_detector(model_dir, False)
    gpu = load_detector(model_dir, True)
    for name, obj in (("cpu", cpu), ("gpu", gpu)):
        start = time.monotonic()
        obj._detect_sync(sample)
        first = (time.monotonic() - start) * 1000
        for _ in range(3):
            obj._detect_sync(sample)
        before = drm_engines()
        cpu_start, wall_start = time.process_time(), time.monotonic()
        latency = []
        for _ in range(30):
            start = time.monotonic()
            detections = obj._detect_sync(sample)
            latency.append((time.monotonic() - start) * 1000)
        after = drm_engines()
        emit(
            kind="inference",
            mode=name,
            first_ms=first,
            warmups=3,
            latency_ms=summary(latency),
            cpu_seconds=time.process_time() - cpu_start,
            wall_seconds=time.monotonic() - wall_start,
            detections=len(detections),
            memory=process_memory(),
            drm_delta_ns={k: after[k] - before[k] for k in before.keys() & after.keys()},
        )
    for width, height in ((640, 360), (640, 176), (640, 180)):
        sample = frame(width, height)
        blob = input_blob(sample, cpu.input_size)
        outputs = [obj._session.run(None, {obj._input_name: blob})[0] for obj in (cpu, gpu)]
        difference = np.abs(outputs[0].astype(np.float64) - outputs[1].astype(np.float64))
        emit(
            kind="numeric_comparison",
            width=width,
            height=height,
            shape=list(outputs[0].shape),
            max_abs=float(difference.max()),
            mean_abs=float(difference.mean()),
            cpu_detections=len(cpu._detect_sync(sample)),
            gpu_detections=len(gpu._detect_sync(sample)),
            real_target_accuracy="INSUFFICIENT",
        )
    for fault in ("exception", "nan", "inf", "negative_inf", "shape", "dtype"):
        for workers in (1, 2, 3, 4):
            obj, count = injected_detector(gpu, fault, workers)
            start = time.monotonic()
            with ThreadPoolExecutor(max_workers=workers) as pool:
                results = list(pool.map(obj._detect_sync, [sample] * workers))
            status = obj._session.reliability_status()
            if (
                count[0] != 1
                or status["cpuRetrySuccess"] != workers
                or obj.active_provider != "CPUExecutionProvider"
            ):
                raise RuntimeError("fallback did not converge to one CPU session")
            emit(
                kind="fault",
                fault=fault,
                workers=workers,
                cpu_sessions=count[0],
                results=[len(r) for r in results],
                elapsed_ms=(time.monotonic() - start) * 1000,
                status=status,
            )
    obj, _ = injected_detector(gpu, "exception")
    try:
        obj._detect_sync(sample, result_is_current=lambda: False)
    except StaleInferenceResult:
        emit(kind="stale_frame", rejected=True)
    else:
        raise RuntimeError("stale frame was accepted")
    unavailable = YoloxDetector(
        model_dir=model_dir,
        threads=1,
        auto_download=False,
        acceleration=AccelerationConfig(
            enabled=True,
            provider="openvino",
            openvino_device="GPU.999",
            openvino_precision="FP32",
            openvino_onnx_backend="openvino",
        ),
    )
    unavailable._load_sync()
    unavailable._detect_sync(sample)
    emit(kind="initialization_failure", provider=unavailable.active_provider)


def media_processes():
    processes = []
    for width, height in ((640, 360), (1280, 350), (1024, 288)):
        path = Path(f"/tmp/synthetic-{width}x{height}.mkv")
        subprocess.run(
            [
                "ffmpeg",
                "-nostdin",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                f"testsrc2=size={width}x{height}:rate=5",
                "-frames:v",
                "10",
                "-c:v",
                "libx264",
                "-preset",
                "ultrafast",
                "-threads",
                "1",
                "-pix_fmt",
                "yuv420p",
                "-y",
                str(path),
            ],
            check=True,
        )
        args = build_analyzer_ffmpeg_args(
            ffmpeg_path="ffmpeg",
            stream_url=str(path),
            detect_fps=1,
            analyze_max_width=640,
            vaapi_device="/dev/dri/renderD128",
            hwaccel_backend="vaapi",
            stream_width=width,
            stream_height=height,
        )
        for flag in ("-rtsp_transport", "-protocol_whitelist", "-probesize", "-analyzeduration"):
            if flag in args:
                index = args.index(flag)
                del args[index : index + 2]
        # Pace local input at its source rate, and repeat it without external connections.
        index = args.index("-i")
        args[index:index] = ["-stream_loop", "-1", "-re"]
        args[1:1] = ["-progress", f"/tmp/progress-{width}x{height}"]
        processes.append(
            subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        )
    return processes


def sustained(model_dir, mode, seconds):
    gpu = load_detector(model_dir, True)
    frames = [frame(w, h, i) for i, (w, h) in enumerate(((640, 360), (640, 176), (640, 180)))]
    cpu_session = None
    if mode == "fallback":
        cpu_session = gpu._session._backend[1]()
    processes = media_processes() if mode == "media" else []
    started = time.monotonic()
    cpu_started = time.process_time()
    latency = []
    last_report = started
    count = 0
    media_engines = [{} for _ in processes]
    try:
        with ThreadPoolExecutor(max_workers=3) as pool:
            while time.monotonic() - started < seconds:
                tick = time.monotonic()
                if any(p.poll() is not None for p in processes):
                    raise RuntimeError("synthetic VA-API reader exited")
                for process, readings in zip(processes, media_engines, strict=True):
                    for key, value in drm_engines(process.pid).items():
                        if key not in readings:
                            readings[key] = [value, value]
                        else:
                            readings[key][1] = max(readings[key][1], value)
                if mode == "fallback":
                    obj, _ = injected_detector(gpu, "exception", cpu_factory=lambda: cpu_session)
                else:
                    obj = gpu

                def run(data, obj=obj):
                    start = time.monotonic()
                    obj._detect_sync(data)
                    return (time.monotonic() - start) * 1000

                latency.extend(pool.map(run, frames))
                count += len(frames)
                if time.monotonic() - last_report >= 60:
                    emit(
                        kind="progress",
                        mode=mode,
                        seconds=time.monotonic() - started,
                        count=count,
                        latency_ms=summary(latency),
                        memory=process_memory(),
                        drm=drm_engines(),
                    )
                    last_report = time.monotonic()
                time.sleep(max(0, 1 - (time.monotonic() - tick)))
    finally:
        for process in processes:
            process.terminate()
        for process in processes:
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
    video_ns = [
        sum(
            end - begin
            for key, (begin, end) in readings.items()
            if "video" in key and "enhance" not in key
        )
        for readings in media_engines
    ]
    media_frames = []
    if processes:
        for path in sorted(Path("/tmp").glob("progress-*")):
            frames_seen = re.findall(r"^frame=(\d+)", path.read_text(), re.M)
            media_frames.append(int(frames_seen[-1]) if frames_seen else 0)
    emit(
        kind="sustained",
        mode=mode,
        seconds=time.monotonic() - started,
        count=count,
        cpu_seconds=time.process_time() - cpu_started,
        latency_ms=summary(latency),
        memory=process_memory(),
        media_video_engine_ns=video_ns,
        media_frames=media_frames,
    )
    if processes and (
        not all(video_ns) or len(media_frames) != len(processes) or not all(media_frames)
    ):
        raise RuntimeError("VA-API video engine or frame progress could not be verified")


def main():
    parser = SafeArgumentParser(description=__doc__)
    parser.add_argument("--model-dir", type=Path, required=True)
    parser.add_argument(
        "--mode", choices=("qualify", "steady", "fallback", "media"), default="qualify"
    )
    parser.add_argument("--seconds", type=int, default=1800)
    args = parser.parse_args()
    path = args.model_dir / "yolox_tiny.onnx"
    with path.open("rb") as model:
        if hashlib.file_digest(model, "sha256").hexdigest() != YOLOX_SHA256["yolox_tiny"]:
            raise RuntimeError("YOLOX Tiny SHA256 mismatch")
    emit(
        kind="environment",
        uid=os.getuid(),
        gid=os.getgid(),
        groups=os.getgroups(),
        render_access=os.access("/dev/dri/renderD128", os.R_OK | os.W_OK),
    )
    if args.mode == "qualify":
        qualify(args.model_dir)
    else:
        sustained(args.model_dir, args.mode, args.seconds)


if __name__ == "__main__":
    run_safely(main)
