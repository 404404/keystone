"""Tests for Keystone's status Web UI, /api/activity ring buffer, and demo renderer."""

from __future__ import annotations

import base64
import importlib.util
import json
import re
from collections import deque
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest
from aiohttp.test_utils import TestClient, TestServer
from PIL import Image

from keystone.app import KeystoneRuntime
from keystone.config import CameraContextConfig, Config
from keystone.face import FaceDetection, FaceRecognizer
from keystone.web_ui import (
    _clip_detail,
    _detect_acceleration,
    _render_dashboard,
    create_status_app,
)
from keystone.worker import (
    ACTIVITY_MAX_ITEMS,
    ACTIVITY_MAX_THUMB_BYTES,
    ACTIVITY_MAX_THUMB_ITEMS,
    WorkerService,
    append_activity,
    encode_activity_thumbnail,
)


def _make_jpeg_bytes(width: int = 320, height: int = 240, *, noisy: bool = False) -> bytes:
    if noisy:
        rng = np.random.default_rng(42)
        arr = rng.integers(0, 256, size=(height, width, 3), dtype=np.uint8)
        img = Image.fromarray(arr, mode="RGB")
    else:
        img = Image.new("RGB", (width, height), (28, 62, 108))
    buf = BytesIO()
    img.save(buf, format="JPEG", quality=92)
    return buf.getvalue()


def _load_demo_script() -> Any:
    script_path = Path(__file__).resolve().parents[1] / "scripts" / "render_demo_dashboard.py"
    spec = importlib.util.spec_from_file_location("render_demo_dashboard", script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ---------------------------------------------------------------------------
# Rendering: minimal, full, future optional fields, and backwards compatibility
# ---------------------------------------------------------------------------


def test_render_minimal_dashboard_2_arg_and_3_arg() -> None:
    html_2 = _render_dashboard({}, [])
    html_3 = _render_dashboard({}, [], None)

    for doc in (html_2, html_3):
        assert "<!doctype html>" in doc
        assert 'http-equiv="refresh"' not in doc
        assert "READY TO ADOPT" in doc
        assert "No events recorded yet." in doc
        assert "fetch(\"/api/status\"" in doc
        assert "fetch(\"/api/events\"" in doc
        assert "fetch(\"/api/activity\"" in doc
        assert "id=\"live-toggle\"" in doc
        assert "id=\"feed-search\"" in doc
        assert "prefers-reduced-motion" in doc


def test_render_full_dashboard_with_optional_future_fields() -> None:
    demo_mod = _load_demo_script()
    status, events, activity = demo_mod.build_demo_data()

    doc = _render_dashboard(status, events, activity)

    # Header + acceleration + Protect info
    assert "Home NVR" in doc
    assert "7.4.112" in doc
    assert "OpenVINO · GPU" in doc
    assert "ADOPTED" in doc
    assert "02AA11BB22CC" in doc
    assert "192.0.2.10" in doc

    # Subsystems & future optional fields
    assert "Protect Control" in doc
    assert "1,482" in doc  # UCP4 commands sum
    assert "Find Anything" in doc
    assert "text: loaded" in doc
    assert "Retroactive backfill" in doc
    assert "qwen3.5:9b" in doc
    assert "3-frame strip" in doc
    assert "4.2s avg" in doc
    assert "3.8s last" in doc
    assert "Native Protect" in doc
    assert "blurry 14" in doc
    assert "small 9" in doc
    assert "low_score 4" in doc
    assert "yaw 3" in doc
    assert "yolox_tiny + cct_s_v2" in doc
    assert "whisper-base int8" in doc
    assert "GFPGAN · loaded" in doc
    assert "Silero VAD" in doc
    assert "YAMNet" in doc
    assert "D-FINE Pkg" in doc

    # Paired ONVIF Cameras Matrix
    assert "Paired ONVIF Cameras" in doc
    assert "Front Porch" in doc
    assert "Driveway East" in doc
    assert "video1" in doc and "video2" in doc and "video3" in doc
    assert "2560×1440@20" in doc

    # Unified Feed content & deduplication (6 events + 3 unique activity-only = 9)
    assert 'id="feed-count">9<' in doc
    assert "7ABC123" in doc
    assert "Alex&#x27;s SUV" in doc
    assert "Sam ↪" in doc
    assert "Could you leave the box behind the planter? Thanks!" in doc
    assert "Dog bark · 92%" in doc
    assert "data:image/jpeg;base64," in doc
    assert "small ×1, yaw ×1" in doc


def test_acceleration_badge_detection_variants() -> None:
    label, _, hw = _detect_acceleration({"acceleration": {"backend": "openvino", "device": "NPU"}})
    assert label == "OpenVINO · NPU" and hw is True

    label, _, hw = _detect_acceleration(
        {"embeddings": {"provider": "OpenVINOExecutionProvider", "device": "GPU"}}
    )
    assert label == "OpenVINO · GPU" and hw is True

    label, _, hw = _detect_acceleration({"embeddings": {"provider": "CPUExecutionProvider"}})
    assert label == "CPU" and hw is False

    assert _clip_detail({"quantization": "int8", "textModelLoaded": False}) == ", int8, text: lazy"
    assert _clip_detail({}) == ""


def test_camera_mac_resolution_via_status_cameras_map() -> None:
    status = {
        "cameras": {"02:11:22:33:44:99": "North Driveway"},
        "aiport": {
            "enabled": True,
            "connected": True,
            "mac": "02DD33EE44FF",
            "pairedCameras": [
                {
                    "deviceId": "021122334499",
                    "width": 1920,
                    "height": 1080,
                    "fps": 20,
                    "relayRunning": True,
                    "bytesSent": 5_242_880,
                    "framesAnalyzed": 1200,
                    "eventsEmitted": 5,
                }
            ],
        },
    }
    doc = _render_dashboard(status, [])
    assert "North Driveway" in doc
    assert "021122334499" in doc


# ---------------------------------------------------------------------------
# XSS escaping & thumbnail sanitization
# ---------------------------------------------------------------------------


def test_xss_escaping_in_html_and_embedded_json() -> None:
    payload = '</script><script>alert("xss")</script>'
    img_onerror = '<img src=x onerror="alert(1)">'

    status = {
        "control": {
            "adopted": True,
            "connected": True,
            "consoleName": f"NVR {payload}",
            "protectVersion": img_onerror,
        },
        "cameras": {"cam-xss": f"Porch {img_onerror}"},
        "aiport": {
            "enabled": True,
            "connected": True,
            "mac": "02DD33EE44FF",
            "pairedCameras": [
                {
                    "deviceId": "cam-xss",
                    "width": 1920,
                    "height": 1080,
                    "fps": 15,
                    "channels": {"video1": {"connected": True, "bytesSent": 1024, "streamName": payload}},
                }
            ],
        },
    }
    events = [
        {
            "timestamp": 1_781_533_320_000,
            "cameraId": "cam-xss",
            "cameraName": f"Porch {img_onerror}",
            "eventId": "evt-xss-1",
            "description": f"Person spotted {payload}",
            "transcript": f"Hello {img_onerror}",
            "tags": [payload, "<b>bold</b>"],
            "identities": [{"name": img_onerror, "source": "face"}],
            "plates": {"plates": [{"plate": payload, "confidence": 0.99}]},
            "thumbnail": "javascript:alert(1)",
            "elapsedMs": 1200,
        },
        {
            "timestamp": 1_781_533_310_000,
            "cameraId": "cam-svg",
            "eventId": "evt-xss-2",
            "description": "SVG thumbnail attempt",
            "thumbnail": "data:image/svg+xml;base64,PHN2Zy8+",
        },
    ]

    doc = _render_dashboard(status, events)

    # No raw unescaped script/img tags anywhere in the HTML document
    assert '<script>alert("xss")</script>' not in doc
    assert '<img src=x onerror="alert(1)">' not in doc
    assert "javascript:alert(1)" not in doc
    assert "data:image/svg+xml" not in doc

    # Embedded initial JSON script tag must safely parse and must not break out of <script>
    match = re.search(
        r'<script id="keystone-initial-data" type="application/json">(.*?)</script>',
        doc,
        re.DOTALL,
    )
    assert match is not None
    raw_json_block = match.group(1)
    assert "</script>" not in raw_json_block
    parsed = json.loads(raw_json_block)
    assert parsed["events"][0]["description"] == f"Person spotted {payload}"


# ---------------------------------------------------------------------------
# HTTP endpoints via aiohttp TestClient
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_status_app_endpoints_backwards_compatible_and_activity() -> None:
    status_data = {"app": "Keystone", "version": "0.1.0", "control": {"adopted": True, "connected": True}}
    events_data = [
        {
            "timestamp": 1_781_533_320_000,
            "cameraId": "cam1",
            "cameraName": "Front Door",
            "eventId": "e1",
            "description": "Delivery person at door",
            "tags": ["person", "delivery"],
            "elapsedMs": 2100,
        }
    ]
    activity_data = [
        {
            "timestamp": 1_781_533_321_000,
            "kind": "enhance",
            "cameraId": "cam1",
            "cameraName": "Front Door",
            "eventId": "enh1",
            "description": "Enhanced face crop via gfpgan",
            "elapsedMs": 820,
        },
        {**events_data[0], "kind": "caption"},
    ]

    # 1. Backwards-compatible 2-arg create_status_app
    app_2arg = create_status_app(lambda: status_data, lambda: events_data)
    async with TestClient(TestServer(app_2arg)) as client:
        r_idx = await client.get("/")
        assert r_idx.status == 200
        assert "Delivery person at door" in await r_idx.text()

        r_st = await client.get("/api/status")
        assert r_st.status == 200
        assert await r_st.json() == status_data

        r_ev = await client.get("/api/events")
        assert r_ev.status == 200
        assert await r_ev.json() == {"events": events_data}

        r_act = await client.get("/api/activity")
        assert r_act.status == 200
        assert await r_act.json() == {"activity": events_data}

        r_hz = await client.get("/healthz")
        assert r_hz.status == 200
        assert await r_hz.json() == {"ok": True}

    # 2. Full 3-arg create_status_app with dedicated activity ring buffer
    app_3arg = create_status_app(lambda: status_data, lambda: events_data, lambda: activity_data)
    async with TestClient(TestServer(app_3arg)) as client:
        r_act = await client.get("/api/activity")
        assert r_act.status == 200
        assert await r_act.json() == {"activity": activity_data}

        r_idx = await client.get("/")
        body = await r_idx.text()
        assert "Enhanced face crop via gfpgan" in body
        assert "Delivery person at door" in body
        # e1 exists in both events_data and activity_data; dedup keeps count at 2
        assert 'id="feed-count">2<' in body


# ---------------------------------------------------------------------------
# Bounded diagnostic ring buffer & thumbnail cap
# ---------------------------------------------------------------------------


def test_encode_activity_thumbnail_enforces_size_cap() -> None:
    # Even a noisy high-resolution image is compressed strictly under 12 KB
    noisy_jpg = _make_jpeg_bytes(640, 480, noisy=True)
    uri = encode_activity_thumbnail(noisy_jpg)
    assert uri is not None
    assert uri.startswith("data:image/jpeg;base64,")
    assert len(uri.encode("ascii")) <= ACTIVITY_MAX_THUMB_BYTES
    raw = base64.b64decode(uri.split(",", 1)[1])
    assert len(raw) <= ACTIVITY_MAX_THUMB_BYTES
    img = Image.open(BytesIO(raw))
    assert max(img.size) <= 96

    # Invalid / corrupt bytes return None safely
    assert encode_activity_thumbnail(b"not-a-jpeg") is None
    assert encode_activity_thumbnail(b"") is None


def test_activity_ring_buffer_bounds_items_and_thumbnails() -> None:
    ring: deque[dict[str, Any]] = deque(maxlen=ACTIVITY_MAX_ITEMS)
    sample_jpg = _make_jpeg_bytes(200, 200)

    for i in range(85):
        append_activity(
            ring,
            {"kind": "face", "cameraId": f"cam-{i}", "description": f"Event {i}", "timestamp": 1000 + i},
            thumb_jpeg=sample_jpg,
        )

    assert len(ring) == ACTIVITY_MAX_ITEMS == 60
    # Newest first
    assert ring[0]["cameraId"] == "cam-84"
    assert ring[-1]["cameraId"] == "cam-25"

    # At most 20 most recent items retain thumbnails; older items have thumbnail stripped
    thumbs = [item["thumbnail"] for item in ring if "thumbnail" in item]
    assert len(thumbs) == ACTIVITY_MAX_THUMB_ITEMS == 20
    assert all("thumbnail" in ring[i] for i in range(20))
    assert all("thumbnail" not in ring[i] for i in range(20, 60))

    total_thumb_bytes = sum(len(t.encode("ascii")) for t in thumbs)
    assert total_thumb_bytes <= ACTIVITY_MAX_THUMB_ITEMS * ACTIVITY_MAX_THUMB_BYTES

    # Malicious or oversized pre-supplied thumbnails are stripped
    append_activity(ring, {"kind": "face", "thumbnail": "javascript:alert(1)"})
    assert "thumbnail" not in ring[0]


def test_worker_record_activity_populates_camera_name_and_runtime_merges(tmp_path: Path) -> None:
    cfg = Config(
        state_dir=tmp_path,
        cameras={
            "cam-01": CameraContextConfig(name="Front Porch"),
            "02:11:22:33:44:02": CameraContextConfig(name="Driveway East"),
        },
    ).resolve_defaults()

    # Construct a minimal WorkerService with dummy collaborators to exercise record_activity
    worker = WorkerService(
        cfg,
        store=SimpleNamespace(mac="02AA11BB22CC", state={}),  # type: ignore[arg-type]
        vision=SimpleNamespace(enabled=False),  # type: ignore[arg-type]
        embedder=SimpleNamespace(),  # type: ignore[arg-type]
        vocab=SimpleNamespace(),  # type: ignore[arg-type]
        notifier=SimpleNamespace(),  # type: ignore[arg-type]
        client_ssl_context=None,  # type: ignore[arg-type]
        media_fingerprint="",
    )
    worker.record_activity({"kind": "caption", "cameraId": "cam-01", "timestamp": 2000})
    worker.record_activity({"kind": "lpr", "cameraId": "021122334402", "timestamp": 3000})

    assert worker.recent_activity[0]["cameraName"] == "Driveway East"
    assert worker.recent_activity[1]["cameraName"] == "Front Porch"
    assert "avgLatencyMs" in worker.status()
    assert "lastLatencyMs" in worker.status()

    # Runtime merges worker + aiport activity sorted newest-first and exposes cameras in status
    runtime = KeystoneRuntime(cfg, embedder=SimpleNamespace(active_provider="CPUExecutionProvider"))  # type: ignore[arg-type]
    runtime.worker = worker
    runtime.aiport = SimpleNamespace(  # type: ignore[assignment]
        status=lambda: {"enabled": True, "connected": True, "pairedCameras": []},
        recent_activity=deque(
            [{"kind": "audio", "cameraId": "021122334402", "cameraName": "Driveway East", "timestamp": 2500}],
            maxlen=60,
        ),
    )
    st = runtime.get_status()
    assert st["cameras"]["cam-01"] == "Front Porch"
    assert st["vision"]["maxFrames"] == cfg.vision.max_frames

    merged = runtime.get_activity()
    assert [m["timestamp"] for m in merged] == [3000, 2500, 2000]


def test_face_recognizer_status_tracks_rejection_reasons(tmp_path: Path) -> None:
    cfg = Config(state_dir=tmp_path).resolve_defaults()
    cfg.faces.enabled = True
    rec = FaceRecognizer(cfg.faces)
    assert rec.status()["rejectedReasons"] == {}

    # Stub analyzer to emit rejected detections
    det_blurry = FaceDetection(
        bbox=(0.0, 0.0, 80.0, 80.0),
        score=0.9,
        landmarks=np.zeros((5, 2), dtype=np.float32),
        image_size=(200, 200),
        quality_ok=False,
        reject_reason="blurry,small",
    )
    rec.analyzer.detect = lambda *_a, **_kw: [det_blurry]  # type: ignore[method-assign]
    rec.analyzer.embed_detections = lambda *_a, **_kw: None  # type: ignore[method-assign]
    rec.gallery.maybe_refresh = lambda: None  # type: ignore[method-assign]

    res = rec.analyze_frames_sync([(1000, _make_jpeg_bytes(200, 200), [])])
    assert res.rejected_reasons == {"blurry": 1, "small": 1}
    assert rec.status()["rejectedReasons"] == {"blurry": 1, "small": 1}


# ---------------------------------------------------------------------------
# Sanitized Demo Dashboard Renderer
# ---------------------------------------------------------------------------


def test_demo_dashboard_renderer_sanitized_and_cli_output(tmp_path: Path) -> None:
    demo_mod = _load_demo_script()
    status, events, activity = demo_mod.build_demo_data()

    out_file = tmp_path / "demo.html"
    rc = demo_mod.main(["--output", str(out_file)])
    assert rc == 0
    assert out_file.is_file()

    rendered = out_file.read_text(encoding="utf-8")
    assert rendered == _render_dashboard(status, events, activity)

    # Verify RFC 5737 / synthetic sanitization (no real LAN RFC 1918 IPs)
    assert "192.0.2.10" in rendered
    assert "192.0.2.1" in rendered
    assert "02AA11BB22CC" in rendered
    assert "02DD33EE44FF" in rendered
    assert "192.168." not in rendered
    assert "10.0." not in rendered
    assert len(status["aiport"]["pairedCameras"]) == 7
    assert status["control"]["protectVersion"] == "7.4.112"
    assert status["acceleration"]["device"] == "GPU"
