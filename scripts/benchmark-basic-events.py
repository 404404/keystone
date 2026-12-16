"""Replay a local recording through the basic detector and tracker. No Protect connection."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import math
import resource
import statistics
import sys
import time
from fractions import Fraction
from pathlib import Path

from keystone.aiport import analyzer_video_filter, iter_jpeg_frames
from keystone.aiport_detector import (
    MotionGate,
    SmartDetectTracker,
    SnapshotRingBuffer,
    YoloxDetector,
)

TYPES = {"person", "vehicle", "animal"}


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def percentile(values: list[float], p: float) -> float | None:
    return sorted(values)[max(0, math.ceil(len(values) * p) - 1)] if values else None


def load_annotations(path: Path) -> list[dict]:
    events = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(events, list):
        raise ValueError("Annotations must be a list")
    result = []
    ids = set()
    for event in events:
        if not isinstance(event, dict):
            raise ValueError("Invalid annotation")
        ident, kind = event.get("id"), event.get("type")
        start, end = event.get("startMs"), event.get("endMs")
        if (not isinstance(ident, str) or not ident or ident in ids or kind not in TYPES
                or type(start) is not int or type(end) is not int or not 0 <= start <= end):
            raise ValueError("Invalid or duplicate annotation")
        ids.add(ident)
        result.append({"id": ident, "type": kind, "startMs": start, "endMs": end})
    return sorted(result, key=lambda e: (e["startMs"], e["id"]))


def score_events(expected: list[dict], emitted: list[dict], end_ms: int, warmup_ms: int) -> dict:
    """Match one first descriptor per track to one annotated visit in the same time interval."""
    scores = {}
    for kind in sorted(TYPES):
        eligible = [e for e in expected if e["type"] == kind
                    and e["startMs"] >= warmup_ms and e["endMs"] <= end_ms]
        matched: set[str] = set()
        delays = []
        false = duplicate = 0
        for event in emitted:
            if event["type"] != kind or not warmup_ms <= event["timeMs"] <= end_ms:
                continue
            candidates = [e for e in eligible if e["startMs"] <= event["timeMs"] <= e["endMs"]]
            match = next((e for e in candidates if e["id"] not in matched), None)
            if match is not None:
                matched.add(match["id"])
                delays.append(event["timeMs"] - match["startMs"])
            elif candidates:
                duplicate += 1
            else:
                false += 1
        scores[kind] = {
            "status": "evaluated" if eligible else "no_annotated_samples",
            "expected": len(eligible), "matched": len(matched), "missed": len(eligible) - len(matched),
            "falsePositive": false if eligible else None,
            "duplicate": duplicate if eligible else None,
            "recall": len(matched) / len(eligible) if eligible else None,
            "firstVisibleToEventMsP50": percentile(delays, 0.50),
            "firstVisibleToEventMsP95": percentile(delays, 0.95),
            "maxDelayMs": max(delays, default=None),
        }
    return scores


async def inspect_video(ffprobe: str, video: Path) -> dict:
    proc = await asyncio.create_subprocess_exec(
        ffprobe, "-v", "error", "-protocol_whitelist", "file,pipe", "-select_streams", "v:0",
        "-show_entries", "stream=codec_name,width,height,avg_frame_rate,duration:format=duration",
        "-of", "json", str(video), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=30)
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    if proc.returncode:
        raise RuntimeError("Unable to inspect local video")
    info = json.loads(stdout)
    if not info.get("streams"):
        raise ValueError("Video has no video stream")
    return {**info["streams"][0], "containerDuration": info.get("format", {}).get("duration")}


async def replay(args: argparse.Namespace) -> dict:
    video = args.video.resolve(strict=True)
    if not video.is_file() or video.suffix.lower() not in {".mp4", ".mkv", ".ts", ".avi", ".mov"}:
        raise ValueError("Input must be a local video file")
    expected = load_annotations(args.annotations)
    media = await inspect_video(args.ffprobe, video)
    try:
        source_fps = float(Fraction(media.get("avg_frame_rate") or "0"))
    except (ValueError, ZeroDivisionError):
        source_fps = None
    requested_ms = args.warmup_ms + args.seconds * 1000
    detector = YoloxDetector(model_dir=args.model_dir, variant="yolox_tiny", auto_download=False,
                             threads=args.threads, confidence_threshold=args.confidence)
    model_hash = sha256(detector.model_path)
    await detector.prepare()
    tracker = SmartDetectTracker(device_id="offline", snapshots=SnapshotRingBuffer(),
                                 allowed_types=set(TYPES))
    gate = MotionGate(threshold=args.motion_threshold)
    cmd = [args.ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-threads", "2",
           "-protocol_whitelist", "file,pipe", "-i", str(video), "-t", str(requested_ms / 1000),
           "-vf", analyzer_video_filter(args.fps, args.width), "-fps_mode", "passthrough",
           "-threads", "1", "-f", "image2pipe", "-vcodec", "mjpeg",
           "-stats_mux_pre", "pipe:2", "-stats_mux_pre_fmt", "frame_pts {pts} {tb}", "pipe:1"]
    proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE,
                                                stderr=asyncio.subprocess.PIPE)
    assert proc.stdout is not None and proc.stderr is not None
    pts: asyncio.Queue[int | None] = asyncio.Queue(maxsize=64)

    async def read_pts() -> None:
        async for line in proc.stderr:
            if line.startswith(b"frame_pts "):
                _, ticks, base = line.split()
                await pts.put(round(int(ticks) * Fraction(base.decode()) * 1000))
        await pts.put(None)

    pts_task = asyncio.create_task(read_pts())
    started = time.perf_counter()
    cpu_start = time.process_time()
    children_start = resource.getrusage(resource.RUSAGE_CHILDREN)
    frames = inferences = gated = 0
    formal_frames = formal_inferences = formal_gated = 0
    formal_started: float | None = None
    formal_cpu_start: float | None = None
    inference_ms: list[float] = []
    emitted: list[dict] = []
    seen: set[tuple[str, int]] = set()
    first_pts: int | None = None
    last_ms = 0
    last_infer_ms = 0
    buf = bytearray()
    try:
        while chunk := await proc.stdout.read(65536):
            buf.extend(chunk)
            for jpeg in iter_jpeg_frames(buf):
                stamp = await asyncio.wait_for(pts.get(), timeout=10)
                if stamp is None:
                    raise RuntimeError("Missing output PTS")
                if first_pts is None:
                    first_pts = stamp
                last_ms = stamp - first_pts
                frames += 1
                formal = last_ms >= args.warmup_ms
                if formal:
                    formal_frames += 1
                    if formal_started is None:
                        formal_started = time.perf_counter()
                        formal_cpu_start = time.process_time()
                motion = gate.has_motion(jpeg)
                infer = (frames == 1 or (not gate.scene_transition and (
                    tracker.needs_inference or motion or last_ms - last_infer_ms >= 60_000)))
                if not infer:
                    gated += 1
                    formal_gated += int(formal)
                dets = []
                if infer:
                    before = time.perf_counter()
                    dets = await detector.detect(jpeg)
                    elapsed_ms = (time.perf_counter() - before) * 1000
                    if formal:
                        inference_ms.append(elapsed_ms)
                    inferences += 1
                    formal_inferences += int(formal)
                    last_infer_ms = last_ms
                if frames == 1:
                    tracker.seed_baseline(dets, wall_ms=last_ms)
                    continue
                if not (infer or tracker.needs_inference or tracker.hold_due(last_ms, last_ms, None)):
                    continue
                events = tracker.update(dets, jpeg, wall_ms=last_ms, stream_ms=last_ms,
                                        frame_timeline_ms=last_ms, box_motion_fn=gate.box_has_motion,
                                        box_foreground_fn=gate.box_has_foreground)
                for event in events:
                    if event["edgeType"] not in {"enter", "moving"}:
                        continue
                    for desc in event["descriptors"]:
                        key = (desc["objectType"], desc["trackerID"])
                        if key[0] in TYPES and key not in seen:
                            seen.add(key)
                            emitted.append({"type": key[0], "timeMs": last_ms})
        rc = await proc.wait()
        await pts_task
        if rc != 0 or frames == 0:
            raise RuntimeError("FFmpeg replay failed or produced no frames")
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
        if not pts_task.done():
            pts_task.cancel()
        await asyncio.gather(pts_task, return_exceptions=True)
    elapsed = time.perf_counter() - started
    children = resource.getrusage(resource.RUSAGE_CHILDREN)
    cpu = time.process_time() - cpu_start
    child_cpu = (children.ru_utime + children.ru_stime
                 - children_start.ru_utime - children_start.ru_stime)
    try:
        duration_ms = min(requested_ms, round(float(media["containerDuration"]) * 1000))
    except (KeyError, TypeError, ValueError, OverflowError):
        duration_ms = last_ms
    return {
        "scope": "offline_component_replay", "videoSha256": sha256(video),
        "annotationsSha256": sha256(args.annotations), "modelSha256": model_hash,
        "inputFileMetadata": media, "scoredThroughMs": duration_ms,
        "settings": {"fpsCap": args.fps, "width": args.width, "threads": args.threads,
                     "confidence": args.confidence, "motionThreshold": args.motion_threshold,
                     "secondsLimit": args.seconds, "warmupMs": args.warmup_ms},
        "provider": detector.active_provider, "sampledFrames": frames, "lastMediaMs": last_ms,
        "inferenceCalls": inferences, "gatedFrames": gated, "localTrackEvents": len(emitted),
        "formalSampledFrames": formal_frames, "formalInferenceCalls": formal_inferences,
        "formalGatedFrames": formal_gated,
        "formalAvailableMs": max(0, duration_ms - args.warmup_ms),
        "requestedFormalSeconds": args.seconds,
        "sourceSupportsRequestedCap": source_fps >= args.fps if source_fps else None,
        "formalWallSeconds": round(time.perf_counter() - formal_started, 3) if formal_started else None,
        "formalPythonCpuSeconds": round(time.process_time() - formal_cpu_start, 3) if formal_cpu_start else None,
        "totalResourceMetricsIncludeWarmup": True,
        "localTrackObservations": emitted,
        "wallSeconds": round(elapsed, 3), "pythonCpuSeconds": round(cpu, 3),
        "ffmpegCpuSeconds": round(child_cpu, 3),
        "peakRssMiB": round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
                            / (2**20 if sys.platform == "darwin" else 2**10), 2),
        "inferenceMsP50": percentile(inference_ms, 0.50), "inferenceMsP95": percentile(inference_ms, 0.95),
        "inferenceMsMean": statistics.mean(inference_ms) if inference_ms else None,
        "scores": score_events(expected, emitted, duration_ms, args.warmup_ms),
        "protectReceived": None, "recordingVerified": False,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--video", type=Path, required=True)
    parser.add_argument("--annotations", type=Path, required=True)
    parser.add_argument("--model-dir", type=Path, required=True)
    parser.add_argument("--ffmpeg", default="ffmpeg")
    parser.add_argument("--ffprobe", default="ffprobe")
    parser.add_argument("--fps", type=float, choices=(1.0, 2.0), default=1.0)
    parser.add_argument("--width", type=int, default=640)
    parser.add_argument("--threads", type=int, default=1)
    parser.add_argument("--seconds", type=int, default=1800)
    parser.add_argument("--warmup-ms", type=int, default=0)
    parser.add_argument("--confidence", type=float, default=0.55)
    parser.add_argument("--motion-threshold", type=float, default=1.8)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if args.width < 320 or args.width % 2 or args.threads < 1 or not 1 <= args.seconds <= 86400 or args.warmup_ms < 0:
        parser.error("Invalid width, threads, duration or warmup")
    result = asyncio.run(replay(args))
    output = json.dumps(result, ensure_ascii=False, indent=2) + "\n"
    if args.output:
        args.output.write_text(output, encoding="utf-8")
    else:
        print(output, end="")


if __name__ == "__main__":
    main()
