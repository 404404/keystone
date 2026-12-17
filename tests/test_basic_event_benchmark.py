"""Offline benchmark scoring and local media smoke tests."""

import argparse
import importlib.util
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from keystone.config import load_config

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("basic_benchmark", ROOT / "scripts/benchmark-basic-events.py")
benchmark = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(benchmark)


def test_basic_preview_overlay_is_valid():
    warnings = []
    cfg = load_config(ROOT / "deploy/preview/basic-events.example.yaml", use_env=False, yaml_warnings=warnings)
    assert not warnings
    assert cfg.aiport.enabled and not cfg.device.enabled
    assert cfg.aiport.detector_variant == "yolox_tiny"
    assert cfg.aiport.detector_threads == 1 and cfg.aiport.detect_fps == 1
    assert cfg.aiport.analyze_max_width == 640 and cfg.aiport.snapshot_max_width == 0
    assert not any((cfg.aiport.package_enabled, cfg.aiport.animal_clip_verify,
                    cfg.aiport.audio_vad_enabled, cfg.aiport.audio_alarms_enabled,
                    cfg.faces.enabled, cfg.lpr.enabled))


def test_score_matches_visits_and_keeps_unobserved_classes_unknown(tmp_path):
    annotations = tmp_path / "annotations.json"
    annotations.write_text(json.dumps([
        {"id": "p1", "type": "person", "startMs": 1000, "endMs": 3000},
        {"id": "p2", "type": "person", "startMs": 5000, "endMs": 6000},
        {"id": "a1", "type": "animal", "startMs": 7000, "endMs": 9000},
    ]))
    expected = benchmark.load_annotations(annotations)
    scores = benchmark.score_events(expected, [
        {"type": "person", "timeMs": 1500}, {"type": "person", "timeMs": 2000},
        {"type": "person", "timeMs": 4000},
    ], end_ms=6500, warmup_ms=0)
    assert scores["person"]["matched"] == 1 and scores["person"]["missed"] == 1
    assert scores["person"]["duplicate"] == 1 and scores["person"]["falsePositive"] == 1
    assert scores["person"]["firstVisibleToEventMsP95"] == 500
    assert scores["animal"]["recall"] is None
    assert scores["vehicle"]["status"] == "no_annotated_samples"


async def test_local_video_replay_with_test_detector(tmp_path, monkeypatch):
    ffmpeg, ffprobe = shutil.which("ffmpeg"), shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        pytest.skip("FFmpeg and FFprobe required")
    video = tmp_path / "sample.mp4"
    subprocess.run([ffmpeg, "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=1",
                    "-t", "4", "-c:v", "mpeg4", str(video)], check=True)
    annotations = tmp_path / "annotations.json"
    annotations.write_text("[]")
    model = tmp_path / "model.onnx"
    model.write_bytes(b"test-only")

    class TestDetector:
        model_path = model
        active_provider = "test-only"

        def __init__(self, **_kwargs):
            pass

        async def prepare(self):
            pass

        async def detect(self, _jpeg):
            return []

    monkeypatch.setattr(benchmark, "YoloxDetector", TestDetector)
    args = argparse.Namespace(video=video, annotations=annotations, model_dir=tmp_path,
                              ffmpeg=ffmpeg, ffprobe=ffprobe, fps=2.0, width=640, threads=1,
                              seconds=4, warmup_ms=0, confidence=0.55, motion_threshold=1.8)
    result = await benchmark.replay(args)
    assert result["sampledFrames"] == 4  # No duplicate frames to fill a 2 FPS cap.
    assert result["formalSampledFrames"] == 4
    assert result["sourceSupportsRequestedCap"] is False
    assert result["inputFileMetadata"]["width"] == 320
    assert result["provider"] == "test-only" and result["protectReceived"] is None
