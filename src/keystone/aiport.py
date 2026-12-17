"""Native UniFi Protect AI Port X (0xa5f5) emulator for third-party ONVIF cameras.

Portions adapted from Olli0103/unifi-protect-local-ai (Apache-2.0); modified for Keystone.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import hashlib
import hmac
import json
import logging
import math
import os
import re
import secrets
import ssl
import sys
import tempfile
import time
import uuid
import zlib
from collections import Counter, deque
from collections.abc import AsyncIterator, Callable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import aiohttp
from aiohttp import web
from PIL import Image
from yarl import URL

from .acceleration import explicit_decode_warning
from .aiport_animal import AnimalDecision, AnimalVerifier
from .aiport_audio import (
    ALL_PROTECT_AUDIO_TYPES,
    FRAME_MS,
    SAMPLE_RATE,
    SPEAK_TYPE,
    WINDOW_SAMPLES,
    AudioEventTracker,
    SileroVadDetector,
    SileroVadStreamState,
    TrailingAudioBuffer,
    YamnetAudioClassifier,
    YamnetStreamState,
    parse_audio_events_settings,
    pcm_s16le_to_float32,
)
from .aiport_camera_clock import CLOCK_STEP_TOLERANCE_MS, CameraClock
from .aiport_detector import (
    Detection,
    MotionGate,
    SmartDetectTracker,
    SmartLine,
    SmartLoiterZone,
    SmartZone,
    SnapshotRingBuffer,
    YoloxDetector,
    parse_protect_lines,
    parse_protect_loiter_zones,
    parse_protect_zones,
)
from .aiport_flv import (
    FlvStreamRelay,
    LocalFlvSubscription,
    VaapiTranscode,
    parse_ffmpeg_video_input,
    redact_credentials,
    redact_stream_urls,
    terminate_process,
)
from .aiport_package import DFinePackageDetector, PackageCameraState
from .aiport_pipeline import (
    FRAME_PROCESS_COMPLETED,
    FRAME_PROCESS_GENERATION_INVALIDATED,
    FRAME_PROCESS_PROCESSING_DEADLINE,
    FRAME_PROCESS_RESULT_TOO_OLD,
    AnalysisFrame,
    BoundedAnalysisFrameBuffer,
    FairInferenceGate,
    analysis_result_expiry_reason,
    analysis_result_is_valid,
    bound_jpeg_buffer,
)
from .aiport_profile_probe import (
    probe_paired_relay,
    resolve_ffprobe,
    verify_rtsp_profile_transport,
)
from .auth import (
    AuthRateLimiter,
    hash_password_sync,
    is_controller_peer,
    matches_controller_hosts,
    resolve_controller_ips,
    verify_credential_sync,
)
from .config import PROTECT_API_PORT, CameraContextConfig, Config, normalize_camera_id
from .control import DeviceStateStore, join_cancelled_task
from .embedder import Embedder
from .face import DetectedFace, FaceRecognizer
from .ffmpeg_security import (
    ProfileMediaSecurityError,
    profile_media_environment,
    validate_profile_rtsp_url,
    verify_profile_media_tools,
)
from .history import HistoryStore
from .hw_probe import probe_vaapi_device as probe_vaapi_device
from .hw_probe import probe_video_decode
from .launchd import AIPORT_SOCKET, activated_sockets
from .lpr import (
    LPR_LOCK_CONFIDENCE,
    LicensePlateRecognizer,
    NativeLprProvider,
    PlateDetection,
    PlateVoteTracker,
)
from .onvif_substream import (
    OnvifProfileStream,
    discover_onvif_profiles,
    discover_onvif_substream,
    profile_view_compatibility_result,
)
from .tls import (
    PinnedTCPConnector,
    build_client_ssl_context,
    build_server_ssl_context,
    ensure_device_certificate,
    load_or_pin_fingerprint,
)
from .worker import ACTIVITY_MAX_ITEMS, append_activity

LOG = logging.getLogger(__name__)

# Protect's RTSPS restream port (same stream tokens as its plain RTSP restream on 7447).
PROTECT_RTSPS_PORT = 7441
CAMERA_NAME_REFRESH_SECONDS = 300


def _analysis_reader_exit_reason(
    returncode: int | None, frame_count: int, failure_reason: str | None = None
) -> str:
    if failure_reason is not None:
        return failure_reason
    if returncode not in (None, 0):
        return "reader_process_exit_nonzero"
    return "reader_restarted" if frame_count else "reader_disconnected"


def _analysis_reader_stderr_category(stderr: bytes | str) -> str:
    """Return a bounded, credential-free category for FFmpeg stderr."""
    text = stderr.decode("utf-8", errors="replace") if isinstance(stderr, bytes) else stderr
    text = text.lower()
    if not text.strip():
        return "no_stderr"
    if re.search(
        r"\b401\b|unauthorized|authentication failed|authorization failed", text
    ):
        return "authentication_rejected"
    if re.search(r"timed out|timeout", text):
        return "network_timeout"
    if re.search(
        r"connection refused|connection reset|network is unreachable|no route to host", text
    ):
        return "network_connectivity"
    if re.search(r"server returned [45]\d\d|method \w+ failed: [45]\d\d", text):
        return "upstream_protocol_error"
    if re.search(r"invalid data|error while decoding|decode error|corrupt input", text):
        return "decode_error"
    if re.search(r"end of file|input/output error|broken pipe", text):
        return "stream_ended"
    return "other"


def _analysis_reader_exit_signal(returncode: int | None) -> int | None:
    return -returncode if returncode is not None and returncode < 0 else None


def _sampled_fps(samples: deque[float]) -> float | None:
    if len(samples) < 2 or samples[-1] <= samples[0]:
        return None
    return round((len(samples) - 1) / (samples[-1] - samples[0]), 2)


def _lookup_configured_camera_name(
    configured_cameras: Mapping[str, CameraContextConfig],
    *identifiers: str,
) -> str:
    for ident in identifiers:
        if not ident:
            continue
        entry = configured_cameras.get(ident)
        if entry and entry.name:
            return entry.name
    norms = {normalize_camera_id(ident) for ident in identifiers if ident}
    if not norms:
        return ""
    for key, entry in configured_cameras.items():
        if entry.name and normalize_camera_id(key) in norms:
            return entry.name
    return ""


def parse_protect_camera_names(
    cameras: Any,
    configured_cameras: Mapping[str, CameraContextConfig],
) -> tuple[dict[str, str], dict[str, str]]:
    """Map Protect camera IDs and MACs to display names, keeping configured aliases ahead."""
    if not isinstance(cameras, list):
        raise ValueError("Expected a list of Protect cameras")
    normalized: dict[str, str] = {}
    display: dict[str, str] = {}
    for camera in cameras:
        if not isinstance(camera, dict):
            continue
        raw_id = camera.get("id")
        camera_id = raw_id.strip() if isinstance(raw_id, str) else ""
        raw_mac = camera.get("mac")
        camera_mac = raw_mac.strip() if isinstance(raw_mac, str) else ""
        if not camera_id and not camera_mac:
            continue
        alias = _lookup_configured_camera_name(configured_cameras, camera_id, camera_mac)
        raw_name = alias or camera.get("name")
        if not isinstance(raw_name, str):
            continue
        clean_name = raw_name.strip()
        if not clean_name:
            continue
        if camera_mac:
            norm_mac = normalize_camera_id(camera_mac)
            normalized[norm_mac] = clean_name
            display[norm_mac] = clean_name
        if camera_id:
            normalized[normalize_camera_id(camera_id)] = clean_name
            display[camera_id] = clean_name
    return normalized, display


async def poll_protect_camera_names(
    config: Config,
    on_cameras: Callable[[Any], None],
) -> None:
    """Periodically refresh Protect camera names via the Integration API."""
    controller = config.controller
    host = controller.host.strip("[]")
    url = URL.build(
        scheme="https",
        host=host,
        port=PROTECT_API_PORT,
        path="/proxy/protect/integration/v1/cameras",
    )
    fingerprint = None
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as session:
        while True:
            try:
                if fingerprint is None:
                    digest, _ = await asyncio.to_thread(
                        load_or_pin_fingerprint,
                        config.state_dir,
                        "api",
                        host,
                        PROTECT_API_PORT,
                        configured_fingerprint=controller.api_fingerprint,
                        auto_pin=controller.auto_pin_tls,
                    )
                    fingerprint = aiohttp.Fingerprint(bytes.fromhex(digest))
                async with session.get(
                    url,
                    headers={"X-API-KEY": controller.api_key},
                    ssl=fingerprint,
                    allow_redirects=False,
                ) as response:
                    if response.status != 200:
                        LOG.warning("Protect camera name lookup returned HTTP %d", response.status)
                    else:
                        on_cameras(await response.json())
            except (OSError, ValueError, aiohttp.ClientError) as exc:
                LOG.warning("Protect camera name lookup failed (%s)", type(exc).__name__)
            await asyncio.sleep(CAMERA_NAME_REFRESH_SECONDS)


@dataclass
class PairedCameraState:
    device_id: str  # Paired camera uppercase MAC
    stream_url: str
    width: int = 1920
    height: int = 1080
    fps: int = 25
    audio: bool = True
    destination: str = ""
    stream_name: str = ""
    relay_channel: str = "video1"
    channels: dict[str, tuple[str, str]] = field(default_factory=dict)
    enabled_types: set[str] = field(default_factory=lambda: {"person", "vehicle", "animal"})
    zones: list[SmartZone] | None = None
    exclude_zones: list[SmartZone] = field(default_factory=list)
    lines: list[SmartLine] = field(default_factory=list)
    loiter_zones: list[SmartLoiterZone] = field(default_factory=list)
    relay: FlvStreamRelay | None = None
    substream_url: str = ""
    substream_ready: bool = False
    substream_width: int = 0
    substream_height: int = 0
    substream_fps: int = 0
    substream_bytes_sent: int = 0
    substream_relay: FlvStreamRelay | None = None
    substream_task: asyncio.Task[None] | None = None
    substream_fallback_task: asyncio.Task[None] | None = None
    analyzer_task: asyncio.Task[None] | None = None
    tracker: SmartDetectTracker | None = None
    stream_requested_at: float = field(default_factory=time.monotonic)
    latest_frame: bytes = b""
    latest_frame_at: float = 0.0  # monotonic seconds when the analyzer stored latest_frame
    snapshot_frames: AnalyzerSnapshotFrames | None = None  # running analyzer's snapshot_max_width output
    analysis_snapshot_dropped_oversize: int = 0
    analysis_snapshot_dropped_for_limit: int = 0
    snapshot_tasks: set[asyncio.Task[bytes | None]] = field(default_factory=set)
    stopping_pipelines: bool = False
    events_emitted: int = 0
    frames_analyzed: int = 0
    detections_processed: int = 0
    basic_detection_counts: Counter[str] = field(default_factory=Counter)
    basic_sent_enter_counts: Counter[str] = field(default_factory=Counter)
    analysis_output_resolution: tuple[int, int] | None = None
    analysis_output_measured_at: str | None = None
    counter_epoch: str = field(default_factory=lambda: datetime.now(UTC).isoformat())
    paired_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())
    pairing_session_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    analyzer_timeline_ms: float = 0.0
    analyzer_disconnected_at: float | None = None
    # (monotonic time, ms) a relay-fed frame waited to be analyzed, keeping only the samples that
    # can still be the longest wait in the last ANALYZER_LAG_WINDOW_S.
    analyzer_lags: deque[tuple[float, int]] = field(default_factory=deque)
    analyzer_overflow_warned_at: float | None = None
    enabled_audio_types: set[str] = field(default_factory=set)  # Protect ChangeAudioEventsSettings
    audio_speak_enabled: bool = False  # Mirror of "alrmSpeak" in enabled_audio_types
    audio_vad_task: asyncio.Task[None] | None = None
    audio_tracker: AudioEventTracker | None = None
    audio_events_emitted: int = 0
    audio_events_by_type: dict[str, int] = field(default_factory=dict)
    last_face_scan: float = 0.0  # monotonic seconds of the last native face scan
    faces_detected: int = 0
    lpr_last_mono: float = 0.0
    plates_recognized: int = 0
    plate_votes: dict[int, PlateVoteTracker] = field(default_factory=dict)
    hwaccel_disabled: bool = False
    hwaccel_backend: str | None = None
    package_state: PackageCameraState | None = None
    packages_detected: int = 0
    # Protect's own restream (ip, port, uri) for a non-AI UniFi camera paired via UiStreamControl
    ui_source: dict[str, Any] | None = None
    profile_generation: int = 1
    profile_discovery_status: str = "not_requested"
    profile_last_refresh: str | None = None
    profile_last_refresh_attempt: str | None = None
    profile_last_refresh_trigger: str | None = None
    profile_next_refresh: str | None = None
    profile_refresh_changes: list[str] = field(default_factory=list)
    profile_catalog_stale: bool = False
    profile_catalog: list[OnvifProfileStream] = field(default_factory=list, repr=False)
    profile_observed_paired: dict[str, Any] | None = None
    profile_discovery_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)
    profile_last_attempt_mono: float = 0.0
    profile_refresh_task: asyncio.Task[Any] | None = field(default=None, repr=False)
    profile_auto_refresh_task: asyncio.Task[Any] | None = field(default=None, repr=False)
    analysis_mode: str = "follow_protect"
    analysis_profile_token: str | None = None
    analysis_source_token: str | None = None
    analysis_source_config_token: str | None = None
    analysis_relay: FlvStreamRelay | None = None
    analysis_candidate_relay: FlvStreamRelay | None = field(default=None, repr=False)
    analysis_fallback_relay: FlvStreamRelay | None = field(default=None, repr=False)
    analysis_status: str = "active"
    analysis_failure: str | None = None
    analysis_switch_failure: str | None = None
    analysis_blocked: bool = False
    analysis_detect_fps: float | None = None
    analysis_max_width: int | None = None
    analysis_snapshot_max_width: int | None = None
    package_detection_override: bool | None = None
    lpr_provider_override: str | None = None
    friendly_name_override: str | None = None
    analysis_generation: int = 0
    analysis_pending_generation: int | None = None
    analysis_switch_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)
    analysis_update_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)
    analysis_ready_event: asyncio.Event = field(default_factory=asyncio.Event, repr=False)
    analysis_restore_task: asyncio.Task[Any] | None = field(default=None, repr=False)
    analysis_reader_restarts: int = 0
    analysis_relay_restarts: int = 0
    analysis_reader_process: asyncio.subprocess.Process | None = field(default=None, repr=False)
    analysis_reader_input_observed: dict[str, Any] | None = field(default=None, repr=False)
    analysis_reader_input_id: str | None = None
    analysis_reader_generation: int = 0
    analysis_reader_started_at: str | None = None
    analysis_reader_started_mono: float = 0.0
    analysis_reader_first_frame_ms: float | None = None
    analysis_reader_last_exit_at: str | None = None
    analysis_reader_last_exit_code: int | None = None
    analysis_reader_last_exit_generation: int | None = None
    analysis_reader_last_exit_pid: int | None = None
    analysis_reader_last_exit_signal: int | None = None
    analysis_reader_last_exit_initiator: str | None = None
    analysis_reader_last_run_seconds: float | None = None
    analysis_reader_last_run_frames: int | None = None
    analysis_reader_last_output_frame_age_at_stop_seconds: float | None = None
    analysis_reader_last_stderr_category: str | None = None
    analysis_reader_last_exception: str | None = None
    analysis_reader_last_restart_at: str | None = None
    analysis_reader_last_warning_mono: float | None = None
    analysis_reader_last_exit_source: str | None = None
    analysis_reader_last_cleanup_duration_ms: float | None = None
    analysis_reader_last_cleanup_requested: bool | None = None
    analysis_reader_last_reconnect_duration_ms: float | None = None
    analysis_reader_last_reconnect_at: str | None = None
    analysis_reader_last_unexpected_exit_mono: float = 0.0
    analysis_reader_input_mode: str | None = None
    analysis_reader_analysis_generation: int | None = None
    analysis_reader_subscription: LocalFlvSubscription | None = field(default=None, repr=False)
    analysis_reader_last_stdout_chunk_at: str | None = None
    analysis_reader_last_stdout_chunk_mono: float = 0.0
    analysis_reader_last_stdout_read_wait_ms: float | None = None
    analysis_reader_last_stdout_chunk_bytes: int | None = None
    analysis_reader_stdout_chunks: int = 0
    analysis_reader_stdout_bytes_since_frame: int = 0
    analysis_reader_pending_output_bytes: int = 0
    analysis_reader_current_run_frames: int = 0
    analysis_reader_current_output_frame_at: str | None = None
    analysis_reader_current_output_frame_mono: float = 0.0
    analysis_reader_current_frame_times: deque[float] = field(
        default_factory=lambda: deque(maxlen=ANALYZER_FPS_SAMPLE_LIMIT), repr=False
    )
    analysis_frame_buffer: BoundedAnalysisFrameBuffer | None = field(default=None, repr=False)
    analysis_consumer_stage: str | None = None
    analysis_consumer_stage_started_mono: float = 0.0
    analysis_consumer_active_sequence: int | None = None
    analysis_consumer_active_started_mono: float = 0.0
    analysis_consumer_active_frame_received_mono: float = 0.0
    analysis_consumer_last_completed_mono: float = 0.0
    analysis_consumer_last_frame_age_ms: float | None = None
    analysis_consumer_last_processing_ms: float | None = None
    analysis_consumer_frame_times: deque[float] = field(
        default_factory=lambda: deque(maxlen=ANALYZER_FPS_SAMPLE_LIMIT), repr=False
    )
    analysis_consumer_queue_waits_ms: deque[tuple[float, float]] = field(
        default_factory=lambda: deque(maxlen=512), repr=False
    )
    analysis_consumer_processing_ms: deque[tuple[float, float]] = field(
        default_factory=lambda: deque(maxlen=512), repr=False
    )
    analysis_pipeline_last_drop_mono: float = 0.0
    analysis_consumer_last_error: str | None = None
    analysis_reader_loop_stage: str | None = None
    analysis_reader_loop_stage_started_mono: float = 0.0
    analysis_reader_current_operation: str | None = None
    analysis_reader_stdout_wait_started_mono: float = 0.0
    analysis_reader_last_failure: str | None = None
    analysis_reader_queue_overflows: int = 0
    analysis_inference_times: deque[tuple[float, float]] = field(
        default_factory=lambda: deque(maxlen=512), repr=False
    )
    analysis_inference_runs: int = 0
    analysis_inference_failures: int = 0
    analysis_inference_last_ms: float | None = None
    package_inference_times: deque[tuple[float, float]] = field(
        default_factory=lambda: deque(maxlen=512), repr=False
    )
    package_inference_attempts: int = 0
    package_inference_runs: int = 0
    package_inference_failures: int = 0
    package_inference_last_ms: float | None = None
    lpr_inference_times: deque[tuple[float, float]] = field(
        default_factory=lambda: deque(maxlen=512), repr=False
    )
    lpr_inference_runs: int = 0
    lpr_inference_failures: int = 0
    lpr_inference_last_ms: float | None = None
    analysis_fallback_count: int = 0
    analysis_last_switch: str | None = None
    analysis_frame_times: deque[float] = field(
        default_factory=lambda: deque(maxlen=ANALYZER_FPS_SAMPLE_LIMIT), repr=False
    )

    def record_analyzer_lag(self, lag_ms: int, now: float) -> None:
        lags = self.analyzer_lags
        while lags and lags[-1][1] <= lag_ms:
            lags.pop()
        lags.append((now, lag_ms))
        while now - lags[0][0] >= ANALYZER_LAG_WINDOW_S:
            lags.popleft()

    def recent_analyzer_lag_ms(self, now: float) -> int:
        """Return the longest wait in the last ANALYZER_LAG_WINDOW_S."""
        return next((lag_ms for at, lag_ms in self.analyzer_lags if now - at < ANALYZER_LAG_WINDOW_S), 0)


# Native Protect face scans run at most this often per camera while a person is visible.
FACE_SCAN_INTERVAL_S = 1.5
_SUBSTREAM_CHANNELS = ("video2", "video3")
# A quality=max snapshot uses the analyzer's frames only while they are this recent.
LIVE_FRAME_MAX_AGE_S = 10.0
ANALYZER_STALL_SECONDS = 180
ANALYSIS_SWITCH_READY_TIMEOUT_S = 60.0
ANALYSIS_PROFILE_OPERATION_TIMEOUT_S = 180.0
# The dashboard reports the longest analysis delay of this window.
ANALYZER_LAG_WINDOW_S = 300.0
ANALYZER_OVERFLOW_WARN_INTERVAL_S = 600.0
# Covers 60 seconds at the supported 30 FPS ceiling; remains hard-bounded above that.
ANALYZER_FPS_SAMPLE_LIMIT = 2048
SOURCE_SNAPSHOT_TIMEOUT_S = 8.0
# The session has no read timeout and heartbeats start only after the upgrade, so bound the handshake.
WS_HANDSHAKE_TIMEOUT_S = 30.0
# AI Port LPR runs at most this often per camera while a vehicle is visible.
LPR_MIN_INTERVAL_S = 1.5
LPR_MOTION_INTERVAL_S = 2.5
SMART_DETECT_TYPES = frozenset({"person", "vehicle", "animal", "package"})
# Smart detect object types Protect may enable via ChangeSmartDetectSettings objectTypes.
SMART_DETECT_OBJECT_TYPES = frozenset({"person", "vehicle", "animal", "licensePlate", "package"})


def person_face_regions(
    dets: list[Any], *, limit: int = 4
) -> list[tuple[float, float, float, float]]:
    """Normalized head-and-shoulders search regions for the person detections in a frame."""
    regions: list[tuple[float, float, float, float]] = []
    persons = sorted(
        (d for d in dets if d.object_type == "person"), key=lambda d: -d.confidence
    )[:limit]
    for d in persons:
        x1, y1, x2, y2 = d.box_norm
        w, h = x2 - x1, y2 - y1
        region = (
            max(0.0, x1 - 0.2 * w),
            max(0.0, y1 - 0.1 * h),
            min(1.0, x2 + 0.2 * w),
            min(1.0, y1 + 0.6 * h),
        )
        if region[2] - region[0] > 0.01 and region[3] - region[1] > 0.01:
            regions.append(region)
    return regions


# Audio pipeline reads 8 Silero frames (256 ms of 16 kHz s16le mono) per batch.
AUDIO_VAD_BATCH_FRAMES = 8
AUDIO_VAD_BATCH_BYTES = AUDIO_VAD_BATCH_FRAMES * 512 * 2
AUDIO_VAD_FIRST_READ_TIMEOUT = 15.0  # No PCM at all within this -> treat the mic as silent
AUDIO_VAD_READ_TIMEOUT = 30.0
AUDIO_VAD_SILENT_BACKOFFS = (30.0, 60.0)


@dataclass(frozen=True, slots=True)
class MediaRoute:
    """A single immutable decision for recording, preview and analysis inputs."""

    recording_url: str = field(repr=False)
    preview_url: str = field(repr=False)
    analysis_url: str = field(repr=False)
    reuse_paired_reader: bool
    profile_token: str | None
    wait_reason: str | None = None


async def _stderr_tail(
    stream: asyncio.StreamReader, on_line: Callable[[bytes], None] | None = None
) -> bytes:
    tail = bytearray()
    pending = bytearray()
    skipping_line = False
    while chunk := await stream.read(4096):
        if on_line is not None:
            pending.extend(chunk)
            while (end := pending.find(b"\n")) >= 0:
                if not skipping_line:
                    on_line(bytes(pending[:end + 1]))
                del pending[:end + 1]
                skipping_line = False
            if len(pending) > 16384:
                pending.clear()
                skipping_line = True
        tail.extend(chunk)
        del tail[:-4096]
    return bytes(tail)


_NETWORK_FAILURE = re.compile(
    r"connection (?:refused|reset|timed out|closed|aborted)|timeout|timed out|end of file|"
    r"i/o error|input/output error|server returned [45]|(?:rtsp|http)[^\n]*\b[45]\d\d\b|"
    r"method \w+ failed: [45]\d\d|network is unreachable|no route to host|broken pipe|failed to resolve|"
    r"temporary failure in name resolution|network is down",
    re.IGNORECASE,
)
_HARDWARE_FAILURE = re.compile(
    r"va-?api|hwaccel|hwdownload|hwframe download|renderd|\bihd|libva|device creation failed|"
    r"videotoolbox|vtdecoder|cvpixelbuffer|scale_vt|hardware accelerator failed|"
    r"no such filter|impossible to convert between the formats",
    re.IGNORECASE,
)
_URI_CAMERA_SEGMENT_RE = re.compile(r"/camera/([^/]+)", re.IGNORECASE)
_URI_MAC_TOKEN_RE = re.compile(r"(?<![0-9A-F])[0-9A-F]{12}(?![0-9A-F])")
_LOCAL_FLV_INPUT = ("-f", "flv", "-analyzeduration", "500000", "-i", "pipe:0")


def _analyzer_scale(max_width: int, *, vaapi: bool) -> str:
    width = max(2, int(max_width))
    width -= width % 2
    if vaapi:
        return f"scale_vaapi=w='trunc(min(iw,{width})/2)*2':h=-2:format=nv12,hwdownload,format=nv12"
    return f"scale=w='trunc(min(iw,{width})/2)*2':h=-2"


def analyzer_video_filter(
    detect_fps: float,
    max_width: int,
    *,
    vaapi: bool = False,
    hwaccel: str | None = None,
    videotoolbox_format: str = "nv12",
    snapshot_max_width: int = 0,
) -> str:
    """ffmpeg -vf chain for the detector sampler: cap width at max_width, never upscale.

    Height is derived (-2 keeps aspect ratio and an even height). Detector boxes, zone tests and
    snapshot crops all work in normalized 0..1 / 0..1000 coordinates of whatever frame size this
    produces, so lowering the cap only reduces decode/scale/JPEG CPU (and snapshot resolution when
    there is no separate snapshot output).

    When ``vaapi=True`` (or ``hwaccel="vaapi"``), frames stay on GPU surfaces through ``fps`` and
    ``scale_vaapi`` so only the downscaled ``detect_fps`` frames are copied to system RAM. When
    ``hwaccel="videotoolbox"``, frames stay on VideoToolbox surfaces through ``fps`` before
    ``hwdownload`` and scaling; forcing ``videotoolbox_vld`` output also makes FFmpeg
    fail instead of silently falling back to software decode while Keystone reports VideoToolbox.

    With ``snapshot_max_width``, this is instead a -filter_complex graph that splits every sampled
    frame into ``[det]`` (``max_width``) and ``[snap]`` (``snapshot_max_width``) outputs, so the
    Nth snapshot frame is the Nth detector frame at higher resolution.
    """
    vaapi = vaapi or hwaccel == "vaapi"
    # Select at most one real input frame per time bucket. Unlike the fps
    # filter, select never synthesizes frames when the source is slower.
    rate = float(detect_fps)
    sample = (
        f"select='isnan(prev_selected_t)+gt(floor(t*{rate}),"
        f"floor(prev_selected_t*{rate}))+lt(t,prev_selected_t)'"
    )
    if hwaccel == "videotoolbox":
        sample += f",hwdownload,format={videotoolbox_format}"
    detect = _analyzer_scale(max_width, vaapi=vaapi)
    if not snapshot_max_width:
        return f"{sample},{detect}"
    snapshot = _analyzer_scale(snapshot_max_width, vaapi=vaapi)
    return f"[0:v:0]{sample},split=2[d][s];[d]{detect}[det];[s]{snapshot}[snap]"


def build_analyzer_ffmpeg_args(
    *,
    ffmpeg_path: str,
    stream_url: str,
    detect_fps: float,
    analyze_max_width: int,
    vaapi_device: str | None = None,
    hwaccel_backend: str | None = None,
    videotoolbox_format: str = "nv12",
    snapshot_max_width: int = 0,
    snapshot_fd: int | None = None,
    stream_width: int = 1920,
    stream_height: int = 1080,
    stdin_flv: bool = False,
    restrict_rtsp_input: bool = False,
    observe_input: bool = False,
) -> list[str]:
    """Build the AI Port analyzer ffmpeg command (with optional hardware decode).

    With ``snapshot_fd``, ffmpeg also writes ``snapshot_max_width`` JPEGs of the same frames to
    that pipe (see ``analyzer_video_filter``); detector JPEGs stay on stdout as the last output.
    """
    # FFmpeg otherwise starts a thread per core for the decoder, the filter graph and each MJPEG
    # encoder, which costs hundreds of MB per camera on many-core hosts. The decoder still sees
    # every frame of the main stream, so software decode of streams above 1080p (1088 is the coded
    # H.264 height) keeps more threads to stay real time. Hardware decode gains nothing from them.
    hw_decode = hwaccel_backend == "videotoolbox" or bool(vaapi_device)
    decode_threads = 2 if hw_decode or stream_width * stream_height <= 1920 * 1088 else 4
    args = [
        ffmpeg_path,
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "info" if observe_input and not stdin_flv else "error",
        *(["-nostats"] if observe_input and not stdin_flv else []),
        *(
            ["-rtsp_transport", "tcp"]
            + (["-protocol_whitelist", "rtsp,tcp,tls"] if restrict_rtsp_input else [])
            if not stdin_flv
            else []
        ),
        "-threads",
        str(decode_threads),
        "-filter_threads",
        "1",
        "-filter_complex_threads",
        "1",
    ]
    filter_hwaccel: str | None = None
    if hwaccel_backend == "videotoolbox":
        filter_hwaccel = "videotoolbox"
        args.extend(
            [
                "-hwaccel",
                "videotoolbox",
                "-hwaccel_output_format",
                "videotoolbox_vld",
            ]
        )
    elif vaapi_device:
        filter_hwaccel = "vaapi"
        args.extend(
            [
                "-hwaccel",
                "vaapi",
                "-hwaccel_device",
                vaapi_device,
                "-hwaccel_output_format",
                "vaapi",
            ]
        )
    video_filter = analyzer_video_filter(
        detect_fps,
        analyze_max_width,
        hwaccel=filter_hwaccel,
        videotoolbox_format=videotoolbox_format,
        snapshot_max_width=snapshot_max_width if snapshot_fd is not None else 0,
    )
    jpeg_pipe = [
        "-threads", "1", "-fps_mode", "passthrough", "-f", "image2pipe", "-vcodec", "mjpeg",
    ]
    args.extend(_LOCAL_FLV_INPUT if stdin_flv else ["-i", stream_url])
    if snapshot_fd is None:
        args.extend(["-an", "-vf", video_filter, "-q:v", "4", *jpeg_pipe, "pipe:1"])
    else:
        # CameraClock inserts its probe output before "-an" and its frame stats before the final
        # "pipe:1", so the detector output must stay last.
        args.extend([
            "-filter_complex", video_filter,
            "-map", "[snap]", "-q:v", "3", *jpeg_pipe, f"pipe:{snapshot_fd}",
            "-an", "-map", "[det]", "-q:v", "4", *jpeg_pipe, "pipe:1",
        ])
    return args


def iter_jpeg_frames(buf: bytearray) -> Iterator[bytes]:
    """Pop complete JPEGs off the front of an image2pipe buffer, leaving any partial frame."""
    while True:
        soi = buf.find(b"\xff\xd8")
        if soi == -1:
            if len(buf) > 2:
                del buf[:-2]
            return
        eoi = buf.find(b"\xff\xd9", soi + 2)
        if eoi == -1:
            if soi > 0:
                del buf[:soi]
            return
        frame = bytes(buf[soi : eoi + 2])
        del buf[: eoi + 2]
        yield frame


class AnalyzerSnapshotFrames:
    """Snapshot-resolution JPEGs from the analyzer's second ffmpeg output, paired by frame order.

    ffmpeg splits each sampled frame into both outputs, so the Nth JPEG here is the Nth detector
    frame. Only a small cache is retained; the analyzer identifies frames that are in flight or
    waiting in its bounded queue.
    """

    MAX_FRAMES = 4
    MAX_BYTES = 8 * 1024 * 1024

    def __init__(self) -> None:
        read_fd, self.write_fd = os.pipe()
        self._read_file = os.fdopen(read_fd, "rb", buffering=0)
        self._frames: dict[int, bytes] = {}
        self.latest = b""  # newest complete JPEG, kept after advance() drops it
        self._latest_sequence = 0
        self._bytes = 0
        self._needed: set[int] = set()
        self._active_sequence: int | None = None
        self.dropped_oversize = 0
        self.dropped_for_limit = 0
        self._count = 0
        self._next = 1  # oldest detector frame the analyzer may still ask for
        self._done = False
        self._arrived = asyncio.Event()
        self._transport: asyncio.ReadTransport | None = None
        self._task: asyncio.Task[None] | None = None

    @property
    def cached_frames(self) -> int:
        return len(self._frames)

    @property
    def cached_bytes(self) -> int:
        return self._bytes

    async def start(self) -> None:
        """Start reading once ffmpeg holds its own copy of the write end."""
        self._close_writer()
        stream = asyncio.StreamReader()
        self._transport, _ = await asyncio.get_running_loop().connect_read_pipe(
            lambda: asyncio.StreamReaderProtocol(stream), self._read_file
        )
        self._task = asyncio.create_task(self._read(stream))

    async def frame(self, index: int, timeout: float = 1.0) -> bytes | None:
        """The snapshot JPEG for 1-based detector frame ``index``, or None if it never arrives."""
        try:
            async with asyncio.timeout(timeout):
                while self._count < index and not self._done:
                    self._arrived.clear()
                    await self._arrived.wait()
        except TimeoutError:
            return None
        return self._frames.get(index)

    def advance(self, index: int) -> None:
        """Drop frames before 1-based detector frame ``index``; the analyzer never looks back."""
        while self._next < index:
            self._drop(self._next)
            self._next += 1
        self._needed = {sequence for sequence in self._needed if sequence >= index}
        self._prune()

    def retain(self, sequences: tuple[int, ...], active_sequence: int | None) -> None:
        """Retain snapshots only for the in-flight frame and currently queued candidates."""
        self._needed = set(sequences)
        self._active_sequence = active_sequence
        self._next = min(self._needed, default=self._count + 1)
        self._prune()

    def close(self) -> None:
        self._close_writer()
        if self._task is not None:
            self._task.cancel()
        if self._transport is not None:
            self._transport.close()
        else:
            self._read_file.close()

    async def wait_closed(self) -> None:
        self.close()
        if self._task is not None:
            await asyncio.gather(self._task, return_exceptions=True)

    async def _read(self, stream: asyncio.StreamReader) -> None:
        buf = bytearray()
        try:
            while chunk := await stream.read(262144):
                buf.extend(chunk)
                for frame in iter_jpeg_frames(buf):
                    self._count += 1
                    self._store(self._count, frame)
                    self._arrived.set()
                if bound_jpeg_buffer(buf):
                    self.dropped_oversize += 1
        finally:
            self._done = True
            self._arrived.set()

    def _close_writer(self) -> None:
        if self.write_fd >= 0:
            os.close(self.write_fd)
            self.write_fd = -1

    def _store(self, sequence: int, frame: bytes) -> None:
        if len(frame) > self.MAX_BYTES:
            self.latest = b""
            self._latest_sequence = 0
            self.dropped_oversize += 1
            return
        if (
            sequence < self._next
            and sequence not in self._needed
            and sequence != self._active_sequence
        ):
            if self._latest_sequence < sequence:
                self.latest = b""
                self._latest_sequence = 0
            return
        previous = self._frames.pop(sequence, None)
        if previous is not None:
            self._bytes -= len(previous)
        while self._frames and (
            len(self._frames) >= self.MAX_FRAMES
            or self._bytes + len(frame) > self.MAX_BYTES
        ):
            victim = next(
                (
                    index for index in self._frames
                    if index != self._active_sequence and index not in self._needed
                ),
                None,
            )
            if victim is None:
                self.latest = b""
                self._latest_sequence = 0
                self.dropped_for_limit += 1
                return
            self._drop(victim)
            self.dropped_for_limit += 1
        self._frames[sequence] = frame
        self._bytes += len(frame)
        # Keep the live preview reference inside the same count/byte-bounded cache.
        self.latest = frame
        self._latest_sequence = sequence

    def _drop(self, sequence: int) -> None:
        frame = self._frames.pop(sequence, None)
        if frame is not None:
            self._bytes -= len(frame)
        if self._latest_sequence == sequence:
            self.latest = b""
            self._latest_sequence = 0

    def _prune(self) -> None:
        for sequence in tuple(self._frames):
            if sequence < self._next and sequence not in self._needed:
                self._drop(sequence)
        while self._frames and (
            len(self._frames) > self.MAX_FRAMES or self._bytes > self.MAX_BYTES
        ):
            victim = next(
                (
                    index for index in self._frames
                    if index != self._active_sequence and index not in self._needed
                ),
                None,
            )
            if victim is None:
                break
            self._drop(victim)


class AiPortService:
    """Emulates a native UniFi UP AI PORT X (0xa5f5) supporting up to 10x 1080p ONVIF cameras."""

    def __init__(
        self,
        config: Config,
        *,
        expected_fingerprint: str,
        detector: YoloxDetector | None = None,
        audio_vad: SileroVadDetector | None = None,
        audio_classifier: YamnetAudioClassifier | None = None,
        face_recognizer: FaceRecognizer | None = None,
        lpr: LicensePlateRecognizer | None = None,
        embedder: Embedder | None = None,
        package_detector: DFinePackageDetector | None = None,
        history: HistoryStore | None = None,
        on_reset: Callable[[], None] | None = None,
    ) -> None:
        self.config = config
        self.history = history
        self.on_reset = on_reset
        # Shared with the AI Key worker (no duplicate model weights in RAM).
        self.face_recognizer = face_recognizer
        self.lpr = lpr
        self.native_lpr_provider = NativeLprProvider(lpr) if lpr is not None else None
        self.embedder = embedder
        self.animal_verifier = AnimalVerifier(config.aiport, embedder)
        self.expected_fingerprint = expected_fingerprint
        self.state_dir = config.state_dir / "aiport"
        self.store = DeviceStateStore(self.state_dir, config.aiport.mac)
        if not self.store.state.get("device_id"):
            self.store.state["device_id"] = str(uuid.uuid4())
            self.store.save()

        self.detector = detector or YoloxDetector(
            model_dir=Path(config.aiport.detector_model_dir or (config.state_dir / "models" / "yolox")),
            variant=config.aiport.detector_variant,
            auto_download=config.aiport.detector_auto_download,
            threads=config.aiport.detector_threads,
            confidence_threshold=config.aiport.confidence_threshold,
            acceleration=config.acceleration,
        )
        self._basic_inference_gate = FairInferenceGate(min(4, config.aiport.detector_threads))
        self.snapshots = SnapshotRingBuffer(max_items=256)
        # Lazy: each audio model is only fetched/loaded when a camera actually enables it.
        self.audio_vad = audio_vad or SileroVadDetector(
            model_dir=Path(
                config.aiport.audio_vad_model_dir or (config.state_dir / "models" / "silero-vad")
            ),
            auto_download=config.aiport.audio_vad_auto_download,
            threads=config.aiport.audio_vad_threads,
            min_dbfs=config.aiport.audio_vad_min_dbfs,
        )
        self.audio_classifier = audio_classifier or YamnetAudioClassifier(
            model_dir=Path(
                config.aiport.audio_alarms_model_dir or (config.state_dir / "models" / "yamnet")
            ),
            auto_download=config.aiport.audio_alarms_auto_download,
            threads=config.aiport.audio_alarms_threads,
            min_dbfs=config.aiport.audio_alarms_min_dbfs,
        )
        # Lazy: D-FINE is only fetched/loaded when >=1 paired camera has "package" enabled.
        self.package_detector = package_detector or DFinePackageDetector(
            model_dir=Path(
                config.aiport.package_model_dir or (config.state_dir / "models" / "dfine-package")
            ),
            quantization=config.aiport.package_quantization,
            auto_download=config.aiport.package_auto_download,
            threads=config.aiport.package_threads,
            confidence_threshold=config.aiport.package_confidence_threshold,
            clip_verify=config.aiport.package_clip_verify,
            clip_min_margin=config.aiport.package_clip_min_margin,
            embedder=embedder,
        )

        self._started_at = time.monotonic()
        self._lock = asyncio.Lock()
        self._cameras_lock = asyncio.Lock()
        self._profile_refresh_semaphore = asyncio.Semaphore(2)
        self._profile_probe_semaphore = asyncio.Semaphore(2)
        self._profile_global_rate_lock = asyncio.Lock()
        self._profile_global_last_attempt_mono = 0.0
        self._profile_refresh_schedule_sequence = 0
        self._media_identity_key = secrets.token_bytes(32)
        self._analysis_profile_path = self.state_dir / "analysis_profiles.json"
        self._analysis_defaults: dict[str, Any] = {}
        self._analysis_profiles = self._load_analysis_profiles()
        self._analysis_profile_lock = asyncio.Lock()
        self._analysis_profile_operations: dict[str, dict[str, Any]] = {}
        self._analysis_profile_operation_tasks: dict[str, asyncio.Task[None]] = {}
        self._active_detections = 0
        self._detection_idle = asyncio.Event()
        self._detection_idle.set()
        self._wake = asyncio.Event()
        self._auth_limiter = AuthRateLimiter()
        self._msg_id = 1
        self._clock_offset_ms = 0
        self._pending_time_sync: dict[int, int] = {}
        self._sessions: dict[str, float] = {}

        self._client_ssl: ssl.SSLContext | None = None
        self._server_ssl: ssl.SSLContext | None = None
        self._mgmt_runner: web.AppRunner | None = None
        self._session: aiohttp.ClientSession | None = None
        self._upload_session: aiohttp.ClientSession | None = None
        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._task: asyncio.Task[None] | None = None
        self._camera_names_task: asyncio.Task[None] | None = None
        self._event_loop_lag_task: asyncio.Task[None] | None = None
        self._event_loop_lag_samples: deque[tuple[float, float]] = deque(maxlen=60)
        self._protect_camera_names: dict[str, str] = {}
        self._protect_camera_display_names: dict[str, str] = {}
        self._state_epoch = 0
        self._adoption_generation = 0
        self._resetting = False
        self._stopping = False
        self._cameras: dict[str, PairedCameraState] = {}
        # Keyed by id(cam) so a fresh pairing may reuse the same device ID while the
        # previous camera object is still being stopped.
        self._retiring_cameras: dict[int, PairedCameraState] = {}
        self._retiring_tasks: dict[int, asyncio.Task[None]] = {}

        self.connected = False
        self.authenticated = False
        self.connections = 0
        self.last_error: str | None = None
        self.command_counts: dict[str, int] = {}
        self.total_smart_events = 0
        self.total_audio_events = 0
        self.total_audio_events_by_type: dict[str, int] = {}
        self._audio_event_seq: dict[str, int] = {}
        self.total_faces = 0
        self.total_packages = 0
        self._package_retry_after = 0.0
        self.total_plates = 0
        self.recent_activity: deque[dict[str, Any]] = deque(maxlen=ACTIVITY_MAX_ITEMS)

    def _camera_name(self, device_id: str) -> str:
        cam = self._cameras.get(normalize_camera_id(device_id))
        if cam is not None and cam.friendly_name_override:
            return cam.friendly_name_override
        return (
            _lookup_configured_camera_name(self.config.cameras, device_id)
            or self.lookup_protect_camera_name(device_id)
        )

    def _effective_analysis_fps(self, cam: PairedCameraState) -> float:
        if cam.analysis_detect_fps is not None:
            return cam.analysis_detect_fps
        return float(self._analysis_defaults.get("detectFps") or self.config.aiport.detect_fps)

    def _effective_analysis_width(self, cam: PairedCameraState) -> int:
        if cam.analysis_max_width is not None:
            return cam.analysis_max_width
        return int(self._analysis_defaults.get("maxWidth") or self.config.aiport.analyze_max_width)

    def _effective_snapshot_width(self, cam: PairedCameraState) -> int:
        if cam.analysis_snapshot_max_width is not None:
            return cam.analysis_snapshot_max_width
        default = self._analysis_defaults.get("snapshotMaxWidth")
        return int(self.config.aiport.snapshot_max_width if default is None else default)

    def _effective_package_enabled(self, cam: PairedCameraState) -> bool:
        enabled = cam.package_detection_override
        if enabled is None:
            enabled = self._analysis_defaults.get("packageEnabled")
        return self.package_advertised and enabled is not False

    def _effective_lpr_provider(self, cam: PairedCameraState) -> str:
        provider = cam.lpr_provider_override or self._analysis_defaults.get("lprProvider") or "native"
        if provider == "native" and not self.lpr_advertised:
            return "unavailable"
        return str(provider)

    def lookup_protect_camera_name(self, camera_id: str) -> str:
        return self._protect_camera_names.get(normalize_camera_id(camera_id), "")

    @property
    def protect_camera_names(self) -> dict[str, str]:
        return dict(self._protect_camera_display_names)

    @property
    def paired_protect_camera_names(self) -> dict[str, str]:
        paired = {normalize_camera_id(cid) for cid in self._cameras}
        return {
            cid: name
            for cid, name in self._protect_camera_display_names.items()
            if normalize_camera_id(cid) in paired
        }

    def _update_camera_names(self, cameras: Any) -> None:
        self._protect_camera_names, self._protect_camera_display_names = (
            parse_protect_camera_names(cameras, self.config.cameras)
        )

    @property
    def native_faces_enabled(self) -> bool:
        """Advertise/emit Protect "face" smart detections (shared FaceRecognizer attached)."""
        return bool(
            self.face_recognizer is not None
            and self.config.faces.enabled
            and self.config.faces.native_protect
        )
    @property
    def bind_host(self) -> str:
        return self.config.effective_aiport_bind_host or "0.0.0.0"

    @property
    def advertise_ip(self) -> str:
        return self.config.effective_aiport_advertise_ip

    @property
    def mac(self) -> str:
        return self.store.mac

    @property
    def adopted(self) -> bool:
        return self.store.adopted

    @property
    def device_id(self) -> str:
        return str(self.store.state["device_id"])

    def _next_msg_id(self) -> int:
        mid = self._msg_id
        self._msg_id += 1
        return mid

    def _credential_snapshot(self) -> tuple[dict[str, Any] | None, bool]:
        cred = self.store.state.get("credential")
        return (dict(cred) if isinstance(cred, dict) else None), self.store.adopted

    def _password_matches(self, username: str | None, password: str | None) -> bool:
        stored_cred, adopted = self._credential_snapshot()
        return verify_credential_sync(
            username,
            password,
            stored_cred=stored_cred,
            adopted=adopted,
            config_username=self.config.aiport.username,
            config_password=self.config.aiport.password,
        )

    def _set_password(self, username: str, new_password: str) -> None:
        self.store.state["credential"] = hash_password_sync(username, new_password)
        self.store.save()

    def get_discovery_info(self) -> dict[str, Any]:
        return {
            "type": self.config.aiport.model,
            "sysid": self.config.aiport.sysid,
            "version": self.config.aiport.firmware_version,
            "mac": self.mac,
            "uptime": int(time.monotonic() - self._started_at),
        }

    def status(self) -> dict[str, Any]:
        now = time.monotonic()
        return {
            "enabled": True,
            "model": self.config.aiport.model,
            "sysid": self.config.aiport.sysid,
            "mac": self.mac,
            "adopted": self.adopted,
            "connected": self.connected,
            "authenticated": self.authenticated,
            "connections": self.connections,
            "lastError": self.last_error,
            "totalSmartEvents": self.total_smart_events,
            "detectorProvider": getattr(self.detector, "active_provider", "unknown"),
            "objectDetector": self.detector.status() if hasattr(self.detector, "status") else {
                "state": "unknown", "ready": bool(getattr(self.detector, "ready", False))
            },
            "animalVerification": self.animal_verifier.status(),
            "analyzeMaxWidth": self.config.aiport.analyze_max_width,
            "analysisDefaults": {
                "configured": dict(self._analysis_defaults),
                "effective": {
                    "detectFps": float(
                        self._analysis_defaults.get("detectFps") or self.config.aiport.detect_fps
                    ),
                    "maxWidth": int(
                        self._analysis_defaults.get("maxWidth") or self.config.aiport.analyze_max_width
                    ),
                    "snapshotMaxWidth": int(
                        self.config.aiport.snapshot_max_width
                        if self._analysis_defaults.get("snapshotMaxWidth") is None
                        else self._analysis_defaults["snapshotMaxWidth"]
                    ),
                    "packageEnabled": self.package_advertised
                    and self._analysis_defaults.get("packageEnabled") is not False,
                    "lprProvider": (
                        "disabled"
                        if self._analysis_defaults.get("lprProvider") == "disabled"
                        else "native" if self.lpr_advertised else "unavailable"
                    ),
                },
            },
            "profileRefreshSettings": self._profile_refresh_settings(),
            "audioVadEnabled": bool(self.config.aiport.audio_vad_enabled),
            "audioVad": self.audio_vad.status(),
            "audioAlarmsEnabled": bool(self.config.aiport.audio_alarms_enabled),
            "audioClassifier": self.audio_classifier.status(),
            "totalAudioEvents": self.total_audio_events,
            "audioEventsByType": dict(self.total_audio_events_by_type),
            "nativeFaces": self.native_faces_enabled,
            "totalFaces": self.total_faces,
            "licensePlateRecognition": self.lpr_advertised,
            "totalPlates": self.total_plates,
            "packageDetection": {
                "enabled": self.package_advertised,
                "scanIntervalSeconds": self.config.aiport.package_scan_interval_seconds,
                **self.package_detector.status(),
                "totalPackages": self.total_packages,
            },
            "pairedCameras": [
                {
                    "deviceId": cam.device_id,
                    "name": self._camera_name(cam.device_id),
                    "width": cam.width,
                    "height": cam.height,
                    "fps": cam.fps,
                    "streamName": cam.stream_name,
                    "relayRunning": bool(
                        (cam.relay and cam.relay.running)
                        or (cam.substream_relay and cam.substream_relay.running)
                    ),
                    "channels": {
                        **(cam.relay.channel_status() if cam.relay else {}),
                        **(cam.substream_relay.channel_status() if cam.substream_relay else {}),
                    },
                    "bytesSent": (cam.relay.bytes_sent if cam.relay else 0)
                    + cam.substream_bytes_sent
                    + (cam.substream_relay.bytes_sent if cam.substream_relay else 0),
                    "substreamActive": bool(
                        cam.substream_ready
                        and cam.substream_relay
                        and cam.substream_relay.running
                    ),
                    "framesAnalyzed": cam.frames_analyzed,
                    "analysisStream": (analysis_status := self._analysis_stream_status(cam, now)),
                    "analyzerStalled": analysis_status["status"]
                    in {"stalled", "reconnecting", "failed"},
                    "analyzerLagMs": cam.recent_analyzer_lag_ms(now),
                    "eventsEmitted": cam.events_emitted,
                    "enabledTypes": sorted(cam.enabled_types),
                    "effectiveSmartDetectTypes": sorted(self._tracker_types(cam)),
                    "audioSpeakEnabled": cam.audio_speak_enabled,
                    "enabledAudioTypes": sorted(cam.enabled_audio_types),
                    "audioVadRunning": bool(
                        cam.audio_vad_task is not None and not cam.audio_vad_task.done()
                    ),
                    "audioEventsEmitted": cam.audio_events_emitted,
                    "audioEventsByType": dict(cam.audio_events_by_type),
                    "facesDetected": cam.faces_detected,
                    "licensePlateEnabled": (
                        "licensePlate" in cam.enabled_types
                        and self._effective_lpr_provider(cam) == "native"
                    ),
                    "platesRecognized": cam.plates_recognized,
                    "lprProvider": self._effective_lpr_provider(cam),
                    "vaapiActive": cam.hwaccel_backend == "vaapi",
                    "hwaccelBackend": cam.hwaccel_backend,
                    "packageEnabled": self._effective_package_enabled(cam)
                    and "package" in cam.enabled_types,
                    "friendlyName": cam.friendly_name_override,
                    "packagesDetected": cam.packages_detected,
                    "profileDiscovery": {
                        "status": cam.profile_discovery_status,
                        "lastRefresh": cam.profile_last_refresh,
                        "lastSuccessfulRefresh": cam.profile_last_refresh,
                        "lastRefreshAttempt": cam.profile_last_refresh_attempt,
                        "refreshTrigger": cam.profile_last_refresh_trigger,
                        "nextScheduledRefresh": cam.profile_next_refresh,
                        "detectedChanges": list(cam.profile_refresh_changes),
                        "cacheFresh": not cam.profile_catalog_stale,
                        "refreshInProgress": bool(
                            cam.profile_refresh_task is not None
                            and not cam.profile_refresh_task.done()
                        ),
                        "protectDeclared": {
                            "encoding": None,
                            "width": cam.width,
                            "height": cam.height,
                            "fps": cam.fps,
                            "bitrateKbps": None,
                            "audio": cam.audio,
                        },
                        "observedPaired": (
                            getattr(cam.relay, "input_observed", None) if cam.relay else None
                        ) or cam.profile_observed_paired,
                        "profiles": [
                            {
                                "name": option.profile.name or option.profile.token,
                                "token": option.profile.token,
                                "discovered": True,
                                "matchesPairedStream": option.matches_paired_stream,
                                "sourceMatched": self._profile_source_matched(cam, option),
                                "eligibilityReason": self._profile_eligibility_reason(cam, option),
                                "playable": (option.playback or {}).get("status") == "playable",
                                "status": self._profile_public_status(option),
                                "playback": option.playback,
                                "viewCompatible": option.view_compatible,
                                "selected": (
                                    cam.analysis_mode == "profile"
                                    and cam.analysis_profile_token == option.profile.token
                                ),
                                "active": (
                                    cam.analysis_mode == "profile"
                                    and cam.analysis_profile_token == option.profile.token
                                    and self._analysis_profile_is_active(cam, option.profile.token, now)
                                ),
                                "encoding": option.profile.encoding,
                                "width": option.profile.width,
                                "height": option.profile.height,
                                "fps": option.profile.fps or None,
                                "bitrateKbps": option.profile.bitrate_kbps or None,
                                "audio": option.profile.has_audio,
                                "observed": (
                                    (
                                        getattr(cam.relay, "input_observed", None) if cam.relay else None
                                    ) or cam.profile_observed_paired
                                    if option.matches_paired_stream
                                    else option.observed
                                ),
                            }
                            for option in cam.profile_catalog
                        ],
                    },
                }
                for cam in self._cameras.values()
            ],
        }

    @property
    def lpr_advertised(self) -> bool:
        """Native AI Port LPR: a shared recognizer is attached and lpr.native_protect is on."""
        return bool(
            self.lpr is not None and self.config.lpr.enabled and self.config.lpr.native_protect
        )

    @property
    def package_advertised(self) -> bool:
        """Native AI Port package detection (Protect ``package`` + ``packageMaincam``)."""
        return bool(self.config.aiport.package_enabled)

    def _tracker_types(self, cam: PairedCameraState) -> set[str]:
        types = set(cam.enabled_types)
        # Protect may retain settings from a prior pairing. Local switches win.
        if not self._effective_package_enabled(cam):
            types.discard("package")
        if self._effective_lpr_provider(cam) != "native":
            types.discard("licensePlate")
        if not self.native_faces_enabled:
            types.discard("face")
        if "licensePlate" in types and self._effective_lpr_provider(cam) == "native":
            types.add("vehicle")  # Plates are read off tracked vehicles
        return types

    def _refresh_tracker_types(self, cam: PairedCameraState) -> None:
        if cam.tracker is not None:
            cam.tracker.allowed_types = self._tracker_types(cam)

    @property
    def supported_audio_types(self) -> tuple[str, ...]:
        """Protect ``AUDIO_TYPES`` advertised for audio-capable paired cameras."""
        ap = self.config.aiport
        return tuple(
            t
            for t in ALL_PROTECT_AUDIO_TYPES
            if (t == SPEAK_TYPE and ap.audio_vad_enabled)
            or (t != SPEAK_TYPE and ap.audio_alarms_enabled)
        )

    def _features_payload(self, *, has_audio: bool = True) -> dict[str, Any]:
        smart_detect = ["person", "vehicle", "animal", "lineCrossing", "lineCrossingCounting"]
        if self.package_advertised:
            # Protect 7.4 uses "package" for smartDetectTypes and "packageMaincam" for
            # hasPackageZoneSupportForPrimaryLens (package zones on the primary camera lens).
            smart_detect.extend(["package", "packageMaincam"])
        if self.lpr_advertised:
            # Protect excludes AI-Port-paired cameras from AI Key Legacy Camera Enhancement and
            # expects the AI Port itself to emit license plates in EventSmartDetect.
            smart_detect.append("licensePlate")
        if has_audio and self.supported_audio_types:
            # Protect derives featureFlags.smartDetectAudioTypes from this list (AUDIO_TYPES),
            # unlocking speech detection (+ Speech-to-Text) and Smart Audio alarms per camera.
            smart_detect.extend(self.supported_audio_types)
        if self.native_faces_enabled:
            # Protect excludes AI-Port-paired cameras from AI Key Legacy Camera Enhancement and
            # instead expects "face" tracks in this device's own EventSmartDetect stream.
            smart_detect.append("face")
        return {
            "smartDetect": smart_detect,
            "motionDetect": ["enhanced", "stable"],
            "smartDetectZones": True,
            "smartDetectLines": True,
            "smartDetectLoiterZones": True,
            "excludeZone": {"maxZones": 16, "rectangleOnly": False},
            "squareEventThumbnail": True,
            "fullHdSnapshot": True,
            "supportAccessLPOnly": True,
            "audio": ["aac"] if has_audio else [],
            "audioCodecs": ["aac"] if has_audio else [],
            "audioStyle": ["nature"],
            "videoCodecs": ["h264"],
            "videoMode": ["default"],
            "videoModeMaxFps": [30],
            "mic": bool(has_audio),
            "speaker": False,
            "ledIR": False,
            "truedaynight": False,
            "streamEncryptable": False,
            "edgeRecording": False,
            "packageCamera": False,
            "privacyMasks": {"maxMasks": 0},
        }

    @staticmethod
    def _video_channel_payload(
        *,
        name: str,
        width: int,
        height: int,
        fps: int,
        max_bitrate: int,
        min_bitrate: int = 32000,
        stream_id: int = 1,
        stream_ordinal: int = 0,
        destination: str = "",
        stream_name: str = "",
    ) -> dict[str, Any]:
        return {
            "avSerializer": {
                "type": "extendedFlv",
                "destinations": [destination] if destination else [],
                "parameters": {"streamName": stream_name},
            },
            "autoBitrate": True,
            "autoFps": True,
            "bitRateCbrAvg": max_bitrate,
            "bitRateVbrMax": max_bitrate,
            "bitRateVbrMin": min_bitrate,
            "currentVbrBitrate": max_bitrate,
            "enabled": True,
            "fps": fps,
            "gopModel": 0,
            "height": height,
            "horizontalFlip": False,
            "idrInterval": 5,
            "isCbr": False,
            "maxFps": max(30, fps),
            "minClientAdaptiveBitRate": 0,
            "minMotionAdaptiveBitRate": 0,
            "name": name,
            "sourceId": 0,
            "streamId": stream_id,
            "streamOrdinal": stream_ordinal,
            "type": "h264",
            "validBitrateRangeMax": max_bitrate,
            "validBitrateRangeMin": min_bitrate,
            "validFpsValues": [1, 2, 3, 4, 5, 6, 8, 9, 10, 12, 15, 16, 18, 20, 24, 25, 30],
            "verticalFlip": False,
            "width": width,
        }

    @staticmethod
    def _audio_settings_payload(*, enabled: bool = True) -> dict[str, Any]:
        return {
            "bitRate": 64000,
            "channels": 1,
            "description": "audio",
            "enableTemporalNoiseShaping": False,
            "enabled": enabled,
            "mode": "aac",
            "quality": 0,
            "sampleRate": 48000,
            "type": "aac",
            "volume": 100 if enabled else 0,
        }

    def create_mgmt_app(self) -> web.Application:
        app = web.Application(client_max_size=64 * 1024)
        for ver in ("1.1", "1.2"):
            app.router.add_post(f"/api/{ver}/login", self._http_login)
            app.router.add_post(f"/api/{ver}/manage", self._http_manage)
            app.router.add_get(f"/api/{ver}/status", self._http_status)
            app.router.add_get(f"/api/{ver}/info", self._http_status)
            app.router.add_post(f"/api/{ver}/info", self._http_status)
        app.router.add_get("/api/info", self._http_status)
        return app

    def _session_valid(self, request: web.Request) -> bool:
        sid = request.cookies.get("AIROS_SESSIONID")
        if not sid:
            return False
        now = time.monotonic()
        # Prune expired sessions
        expired = [k for k, exp in self._sessions.items() if exp <= now]
        for k in expired:
            self._sessions.pop(k, None)
        for existing, exp in self._sessions.items():
            if hmac.compare_digest(sid, existing) and exp > now:
                return True
        return False

    async def _http_login(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except ValueError:
            return web.json_response({"error": "Invalid JSON"}, status=422)
        if not isinstance(body, dict):
            return web.json_response({"error": "JSON object required"}, status=422)
        async with self._lock:
            stored_cred, adopted = self._credential_snapshot()
            epoch = self._state_epoch
        matched, retry_after = await self._auth_limiter.verify_password(
            request.remote,
            body.get("username"),
            body.get("password"),
            stored_cred=stored_cred,
            adopted=adopted,
            config_username=self.config.aiport.username,
            config_password=self.config.aiport.password,
        )
        if retry_after > 0:
            return web.json_response(
                {"error": "Too many authentication attempts"},
                status=429,
                headers={"Retry-After": str(max(1, math.ceil(retry_after)))},
            )
        if not matched:
            return web.json_response({"error": "Invalid credentials"}, status=401)
        async with self._lock:
            if self._resetting:
                return web.json_response({"error": "Device reset in progress"}, status=409)
            if epoch != self._state_epoch:
                return web.json_response({"error": "Device reset"}, status=409)
            sid = secrets.token_hex(16)
            if len(self._sessions) >= 64:
                oldest = min(self._sessions, key=self._sessions.__getitem__)
                self._sessions.pop(oldest, None)
            self._sessions[sid] = time.monotonic() + 3600.0
        resp = web.json_response({"status": "ok"})
        resp.set_cookie("AIROS_SESSIONID", sid, httponly=True, path="/")
        return resp

    async def _http_status(self, request: web.Request) -> web.Response:
        return web.json_response(
            {
                "name": self.config.aiport.hostname,
                "mac": self.mac,
                "model": self.config.aiport.model,
                "sysid": self.config.aiport.sysid,
                "firmwareVersion": self.config.aiport.firmware_version,
                "uptime": int(time.monotonic() - self._started_at),
                "adopted": self.adopted,
            }
        )

    async def _http_manage(self, request: web.Request) -> web.Response:
        controller = self.config.controller
        controller_ips = await asyncio.to_thread(resolve_controller_ips, controller.host)
        if not is_controller_peer(
            request.remote, controller.host, controller.trusted_peers, controller_ips=controller_ips
        ):
            LOG.warning(
                "Rejected AI Port %s from unauthorized peer %s (controller %s, trusted peers %s)",
                request.path,
                request.remote,
                controller.host,
                controller.trusted_peers,
            )
            return web.json_response({"error": "Controller host not allowed"}, status=403)

        try:
            body = await request.json()
        except ValueError:
            return web.json_response({"error": "Invalid JSON"}, status=422)
        if not isinstance(body, dict):
            return web.json_response({"error": "JSON object required"}, status=422)

        mgmt = body.get("mgmt") if isinstance(body.get("mgmt"), dict) else body
        token = mgmt.get("token")
        hosts = mgmt.get("hosts")
        if not isinstance(token, str) or not token:
            return web.json_response({"error": "Missing adoption token"}, status=400)
        if not isinstance(hosts, list) or not hosts:
            return web.json_response({"error": "Missing controller hosts"}, status=400)

        async with self._lock:
            epoch = self._state_epoch
        if "username" in body or "password" in body:
            async with self._lock:
                stored_cred, adopted = self._credential_snapshot()
            matched_pw, retry_after = await self._auth_limiter.verify_password(
                request.remote,
                body.get("username"),
                body.get("password"),
                stored_cred=stored_cred,
                adopted=adopted,
                config_username=self.config.aiport.username,
                config_password=self.config.aiport.password,
            )
            if retry_after > 0:
                return web.json_response(
                    {"error": "Too many authentication attempts"},
                    status=429,
                    headers={"Retry-After": str(max(1, math.ceil(retry_after)))},
                )
            if not matched_pw:
                LOG.warning("Rejected AI Port /api/1.2/manage from %s: invalid credentials", request.remote)
                return web.json_response({"error": "Invalid credentials"}, status=401)
            session_checked = True
        else:
            session_checked = False

        async with self._lock:
            if self._resetting:
                return web.json_response({"error": "Device reset in progress"}, status=409)
            if epoch != self._state_epoch:
                return web.json_response({"error": "Device reset"}, status=409)
            if not session_checked and not self._session_valid(request):
                LOG.warning("Rejected AI Port /api/1.2/manage from %s: unauthenticated", request.remote)
                return web.json_response({"error": "Authentication required"}, status=401)

            if self.store.adopted:
                return web.json_response({"error": "Already adopted"}, status=409)

            if not matches_controller_hosts(
                hosts,
                controller.host,
                controller.control_port,
                controller_ips=controller_ips,
            ):
                LOG.warning("Rejected AI Port /api/1.2/manage: host mismatch (%r)", hosts)
                return web.json_response({"error": "Controller host mismatch"}, status=400)

            self.store.state["management"] = {
                "token": token,
                "hosts": [f"{self.config.controller.host}:{self.config.controller.control_port}"],
                "protocol": "wss",
            }
            self.store.save()
            self._adoption_generation += 1
            self._wake.set()
            ws = self._ws
        if ws is not None and not ws.closed:
            await ws.close()
        LOG.info("Accepted Protect AI Port adoption from %s; connecting avclient WSS", request.remote)
        return web.json_response({"status": "ok"})

    async def start(self) -> None:
        if self._task is not None:
            return
        self._stopping = False
        cert_path, key_path = ensure_device_certificate(
            self.state_dir, self.mac, self.advertise_ip
        )
        self._client_ssl = build_client_ssl_context(cert_path, key_path)
        self._server_ssl = (
            build_server_ssl_context(cert_path, key_path)
            if self.config.aiport.mgmt_use_tls
            else None
        )

        decode_warning = await asyncio.to_thread(
            explicit_decode_warning, self.config.acceleration, self.config.ffmpeg_path,
        )
        if decode_warning:
            LOG.warning("%s", decode_warning)

        # Warm YOLOX detector upfront so pairing a camera emits smart events immediately
        await self.detector.prepare()

        # Scrub any legacy persisted paired_cameras (Protect re-sends fresh RTSP URLs via runAllStreams)
        if "paired_cameras" in self.store.state:
            self.store.state.pop("paired_cameras", None)
            self.store.save()

        # Start HTTPS /api/1.2/* management server
        mgmt_app = self.create_mgmt_app()
        self._mgmt_runner = web.AppRunner(mgmt_app, access_log=None)
        await self._mgmt_runner.setup()
        sockets = []
        port = self.config.aiport.mgmt_port
        if port not in (0, 443):
            LOG.warning(
                "AI Port mgmt_port is %d, but UniFi Protect hardcodes TCP 443 for AI Port adoption; "
                "adoption will fail unless port 443 is redirected to %d.",
                port,
                port,
            )
        try:
            if port == 443:
                sockets = activated_sockets(AIPORT_SOCKET)
            if sockets:
                for sock in sockets:
                    await web.SockSite(self._mgmt_runner, sock, ssl_context=self._server_ssl).start()
            else:
                await web.TCPSite(
                    self._mgmt_runner,
                    host=self.bind_host,
                    port=port,
                    ssl_context=self._server_ssl,
                ).start()
        except BaseException as exc:
            await self._mgmt_runner.cleanup()
            for sock in sockets:
                sock.close()
            if isinstance(exc, PermissionError) and sys.platform == "darwin" and port == 443:
                if self.config.device.enabled:
                    hint = "Run 'sudo keystone macos install-daemons', or use the README's pf redirect."
                else:
                    hint = "Use a dedicated launchd plist with socket activation, or use the README's pf redirect."
                raise PermissionError(f"AI Port TCP 443 requires launchd socket activation. {hint}") from exc
            if isinstance(exc, OSError) and exc.errno == errno.EADDRINUSE:
                if port == 443:
                    msg = (
                        f"AI Port failed to bind {self.bind_host}:443 (address already in use). "
                        "Another service on this host (such as a NAS web UI or reverse proxy) owns TCP 443. "
                        "UniFi Protect hardcodes port 443 for AI Port adoption, so changing aiport.mgmt_port "
                        "alone will fail adoption. Move the conflicting service off port 443, give the AI Port "
                        "its own LAN IP (aiport.bind_host + aiport.advertise_ip or Docker macvlan), or set "
                        "aiport.enabled: false."
                    )
                else:
                    msg = f"AI Port failed to bind {self.bind_host}:{port} (address already in use)."
                LOG.error("%s", msg)
                raise OSError(exc.errno, msg) from exc
            raise
        LOG.info(
            "AI Port management %s listening on %s:%d (MAC=%s, IP=%s, model=%s)",
            "HTTPS" if self._server_ssl else "HTTP",
            self.bind_host,
            self.config.aiport.mgmt_port,
            self.mac,
            self.advertise_ip,
            self.config.aiport.model,
        )

        connector = PinnedTCPConnector(
            ssl_context=self._client_ssl,
            expected_fingerprint=self.expected_fingerprint,
        )
        self._session = aiohttp.ClientSession(
            connector=connector,
            timeout=aiohttp.ClientTimeout(total=None, sock_connect=15),
        )
        upload_connector = PinnedTCPConnector(
            ssl_context=self._client_ssl,
            expected_fingerprint=self.expected_fingerprint,
        )
        self._upload_session = aiohttp.ClientSession(
            connector=upload_connector,
            timeout=aiohttp.ClientTimeout(total=20, sock_connect=10),
        )
        self._task = asyncio.create_task(self._run_loop(), name="keystone-aiport")
        self._event_loop_lag_task = asyncio.create_task(
            self._sample_event_loop_lag(), name="keystone-aiport-event-loop-lag",
        )
        if self.config.controller.api_key:
            self._camera_names_task = asyncio.create_task(
                poll_protect_camera_names(self.config, self._update_camera_names),
                name="keystone-aiport-camera-names",
            )

    async def stop(self) -> bool:
        first_ok = True
        # Invalidate in-flight RPC mutations before awaiting optional helpers or cameras.
        self._stopping = True
        async with self._lock:
            self._state_epoch += 1
        if self._event_loop_lag_task is not None:
            self._event_loop_lag_task.cancel()
            await join_cancelled_task(self._event_loop_lag_task)
            self._event_loop_lag_task = None
        if self._camera_names_task is not None:
            self._camera_names_task.cancel()
            await join_cancelled_task(self._camera_names_task)
            self._camera_names_task = None
        # Flush active audio events while the avclient socket is still writable.
        try:
            first_ok = bool(await self._clear_camera_pipelines())
        except Exception:
            LOG.exception("AI Port camera cleanup failed during shutdown; retained for retry")
            first_ok = False
        if self._task is not None:
            self._task.cancel()
            await join_cancelled_task(self._task)
            self._task = None
        # Catch cameras a late handler paired before cancellation. The second pass decides
        # the final outcome: a successful retry means no work remains.
        try:
            cleanup_ok = bool(await self._clear_camera_pipelines())
        except Exception:
            LOG.exception("AI Port late camera cleanup failed during shutdown; retained for retry")
            cleanup_ok = False
        if not first_ok and cleanup_ok:
            LOG.warning("AI Port camera cleanup failed on the first pass but completed on retry")
        if self._ws is not None and not self._ws.closed:
            await self._ws.close()
        self._ws = None
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None
        if self._upload_session is not None and not self._upload_session.closed:
            await self._upload_session.close()
        self._upload_session = None
        await self.animal_verifier.close()
        await self._basic_inference_gate.drain()
        if self._mgmt_runner is not None:
            await self._mgmt_runner.cleanup()
            self._mgmt_runner = None
        self.connected = False
        self.authenticated = False
        return cleanup_ok

    async def _sample_event_loop_lag(self) -> None:
        """Keep a bounded, service-wide one-second event-loop scheduling lag sample."""
        deadline = time.monotonic() + 1.0
        while True:
            await asyncio.sleep(max(0.0, deadline - time.monotonic()))
            now = time.monotonic()
            self._event_loop_lag_samples.append((now, max(0.0, (now - deadline) * 1000)))
            deadline += 1.0
            if deadline <= now:
                deadline = now + 1.0

    def _ws_url_and_headers(self) -> tuple[str, dict[str, str]]:
        host = self.config.controller.host
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        token = (self.store.state.get("management") or {}).get("token")
        url = f"wss://{host}:{self.config.controller.control_port}/camera/1.0/ws"
        if token and not self.adopted:
            url += f"?token={token}"
        headers = {
            "camera-mac": self.mac,
            "camera-model": self.config.aiport.sysid,
            "camera-ip": self.advertise_ip,
            "camera-firmware": self.config.aiport.firmware_version,
            "adopted": "true" if self.adopted else "false",
            "device-id": self.device_id,
        }
        return url, headers

    async def _run_loop(self) -> None:
        backoff = 1.0
        while not self._stopping:
            self._wake.clear()
            has_token = bool((self.store.state.get("management") or {}).get("token"))
            if not self.adopted and not has_token:
                # Wait until Protect calls POST /api/1.2/manage
                await self._wake.wait()
                continue
            try:
                await self._connect_once()
                backoff = 1.0
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.connected = False
                self.authenticated = False
                self.last_error = redact_credentials(f"{type(exc).__name__}: {exc}")
                LOG.warning("AI Port avclient WSS disconnected (%s); retrying in %.0fs", self.last_error, backoff)
                backoff = min(30.0, backoff * 2)
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._wake.wait(), timeout=backoff)

    async def _send_msg(
        self,
        function_name: str,
        payload: dict[str, Any] | None = None,
        *,
        response_expected: bool = False,
        in_response_to: int = 0,
    ) -> int:
        ws = self._ws
        if ws is None or ws.closed:
            return 0
        mid = self._next_msg_id()
        wall_s = (int(time.time() * 1000) + self._clock_offset_ms) / 1000.0
        ts_iso = datetime.fromtimestamp(wall_s, tz=UTC).isoformat(timespec="milliseconds").replace(
            "+00:00", "Z"
        )
        frame = {
            "from": "ubnt_avclient",
            "to": "UniFiVideo",
            "responseExpected": response_expected,
            "functionName": function_name,
            "payload": payload if payload is not None else {},
            "messageId": mid,
            "inResponseTo": in_response_to,
            "timeStamp": ts_iso,
        }
        try:
            await ws.send_str(json.dumps(frame, separators=(",", ":")))
        except (aiohttp.ClientError, ConnectionError, RuntimeError) as exc:
            LOG.debug("Skipping avclient send %s on closing transport: %s", function_name, exc)
            return 0
        return mid

    async def _connect_once(self) -> None:
        assert self._session is not None
        async with self._lock:
            epoch = self._state_epoch
            generation = self._adoption_generation
        url, headers = self._ws_url_and_headers()
        handlers: set[asyncio.Task[None]] = set()
        time_sync_task: asyncio.Task[None] | None = None

        async with asyncio.timeout(WS_HANDSHAKE_TIMEOUT_S):
            ws = await self._session.ws_connect(
                url,
                protocols=("secure_transfer",),
                headers=headers,
                heartbeat=20,
                autoclose=True,
                autoping=True,
            )
        # aiohttp < 3.11 responses lack __aenter__; the old context manager only closed the socket.
        async with contextlib.AsyncExitStack() as stack:
            stack.push_async_callback(ws.close)
            async with self._lock:
                superseded = generation != self._adoption_generation
                if not superseded:
                    self._ws = ws
                    self.connected = True
                    self.authenticated = False
                    self.last_error = None
                    self.connections += 1
            if superseded:
                await ws.close()
                return
            LOG.info(
                "Connected AI Port avclient WSS to %s (MAC=%s, adopted=%s, protocol=%s)",
                url.split("?")[0],
                self.mac,
                self.adopted,
                ws.protocol,
            )

            # 1. Send ubnt_avclient_hello immediately
            uptime = max(1, int(time.monotonic() - self._started_at))
            await self._send_msg(
                "ubnt_avclient_hello",
                {
                    "adoptionCode": None,
                    "connectionHost": self.config.controller.host,
                    "connectionSecurePort": self.config.controller.control_port,
                    "fwVersion": self.config.aiport.firmware_version,
                    "hwrev": 1,
                    "idleTime": 0,
                    "ip": self.advertise_ip,
                    "mac": self.mac,
                    "model": self.config.aiport.model,
                    "name": self.config.aiport.hostname,
                    "protocolVersion": 67,
                    "rebootTimeoutSec": 30,
                    "semver": self.config.aiport.firmware_version,
                    "totalLoad": 0.1,
                    "upgradeTimeoutSec": 150,
                    "uptime": uptime,
                    "upSince": int(time.time() * 1000) - uptime * 1000,
                    "features": self._features_payload(),
                },
                response_expected=True,
            )

            time_sync_task = asyncio.create_task(self._time_sync_loop(), name="keystone-aiport-ts")

            try:
                async for msg in ws:
                    raw_text: str | None = None
                    if msg.type == aiohttp.WSMsgType.TEXT:
                        raw_text = msg.data
                    elif msg.type == aiohttp.WSMsgType.BINARY:
                        raw_bytes = msg.data
                        if raw_bytes[:1] == b"\x78":
                            with contextlib.suppress(zlib.error):
                                raw_bytes = zlib.decompress(raw_bytes)
                        raw_text = raw_bytes.decode("utf-8", errors="replace")
                    elif msg.type == aiohttp.WSMsgType.ERROR:
                        raise ConnectionError(f"AI Port WSS error (close_code={ws.close_code})")
                    if raw_text is None:
                        continue
                    parsed = self._parse_msg(raw_text)
                    if parsed is None:
                        continue
                    if (
                        str(parsed.get("functionName") or "") == "factoryReset"
                        and not int(parsed.get("inResponseTo") or 0)
                    ):
                        # Commit the reset inline: a following CLOSE must not cancel the
                        # handler before it persists the unadopted state. A failed or
                        # superseded reset leaves the connection alive.
                        if await self._handle_msg(parsed, epoch, generation):
                            break
                        continue
                    task = asyncio.create_task(
                        self._handle_msg(parsed, epoch, generation)
                    )
                    handlers.add(task)
                    task.add_done_callback(handlers.discard)
            finally:
                owned: list[asyncio.Task[None]] = []
                if time_sync_task is not None:
                    time_sync_task.cancel()
                    owned.append(time_sync_task)
                for task in handlers:
                    task.cancel()
                owned.extend(handlers)
                try:
                    if owned:
                        await asyncio.gather(*owned, return_exceptions=True)
                finally:
                    self._ws = None
                    self.connected = False
                    self.authenticated = False

    async def _time_sync_loop(self) -> None:
        while True:
            await asyncio.sleep(30.0)
            if self._ws is None or self._ws.closed:
                return
            t0 = int(time.time() * 1000)
            mid = await self._send_msg("ubnt_avclient_timeSync", {}, response_expected=True)
            if mid:
                self._pending_time_sync[mid] = t0

    def _parse_msg(self, raw: str) -> dict[str, Any] | None:
        try:
            msg = json.loads(raw)
        except ValueError:
            LOG.warning("Invalid JSON from Protect avclient: %r", raw[:120])
            return None
        return msg if isinstance(msg, dict) else None

    async def _handle_msg(
        self, msg: dict[str, Any], epoch: int, generation: int
    ) -> bool:
        fn = str(msg.get("functionName") or "")
        msg_id = int(msg.get("messageId") or 0)
        in_resp = int(msg.get("inResponseTo") or 0)
        resp_expected = bool(msg.get("responseExpected", False))
        payload = msg.get("payload") if isinstance(msg.get("payload"), dict) else {}

        if in_resp:
            if fn == "ubnt_avclient_timeSync" and in_resp in self._pending_time_sync:
                t0 = self._pending_time_sync.pop(in_resp)
                t3 = int(time.time() * 1000)
                t1 = int(payload.get("t1") or 0)
                t2 = int(payload.get("t2") or 0)
                if t1 and t2:
                    self._clock_offset_ms = ((t1 - t0) + (t2 - t3)) // 2
            elif fn == "ubnt_avclient_hello":
                LOG.info(
                    "AI Port hello acknowledged by Protect (%s %s)",
                    payload.get("controllerName", "?"),
                    payload.get("controllerVersion", "?"),
                )
            return False

        self.command_counts[fn] = self.command_counts.get(fn, 0) + 1
        LOG.debug("AI Port RPC: %s (id=%d, resp=%s)", fn, msg_id, resp_expected)

        reset_committed = False
        try:
            try:
                reply = await self._dispatch_rpc(fn, payload, epoch, generation)
                reset_committed = fn == "factoryReset" and bool(
                    reply.pop("_resetCommitted", False)
                )
            except Exception as exc:
                LOG.exception("AI Port RPC %s failed: %s", fn, exc)
                reply = {"status": "error", "description": str(exc)}

            if resp_expected:
                await self._send_msg(fn, reply, response_expected=False, in_response_to=msg_id)
        finally:
            if fn == "factoryReset":
                # Hold the enrollment barrier through the reply attempt; a failed or
                # superseded reset never reaches this commit flag.
                self._resetting = False
            if reset_committed:
                # The owning reader breaks out after this inline reset and closes its own
                # socket; waking the loop is the only signal it needs.
                self._wake.set()
                if self.on_reset is not None:
                    try:
                        self.on_reset()
                    except Exception:
                        LOG.exception("AI Port reset callback failed")
        return reset_committed

    def _is_current(self, epoch: int) -> bool:
        """A connection that predates an adoption reset must not mutate state."""
        return epoch == self._state_epoch

    async def _dispatch_rpc(
        self,
        fn: str,
        payload: dict[str, Any],
        epoch: int | None = None,
        generation: int | None = None,
    ) -> dict[str, Any]:
        if epoch is None:
            epoch = self._state_epoch
        if generation is None:
            generation = self._adoption_generation
        if fn == "ubnt_avclient_paramAgreement":
            async with self._lock:
                if generation != self._adoption_generation:
                    return {"status": "error", "description": "connection superseded"}
                if not self._is_current(epoch):
                    return {"status": "error", "description": "device reset"}
                if not self.store.adopted:
                    self.store.state["adopted"] = True
                    mgmt = self.store.state.get("management")
                    if isinstance(mgmt, dict):
                        mgmt.pop("token", None)
                    self.store.save()
                    LOG.info("AI Port adoption confirmed by Protect paramAgreement!")
                self.authenticated = True
            return {
                "authToken": secrets.token_hex(16),
                "features": self._features_payload(),
            }

        if fn == "GetStreamList":
            return {
                "list": [
                    {
                        "deviceID": cam.device_id,
                        "points": 3,
                        "streamUrl": cam.stream_url,
                        "type": "ui" if cam.ui_source else "onvif",
                        **(cam.ui_source or {}),
                    }
                    for cam in self._cameras.values()
                ]
            }

        if fn == "ResetAIPortStreams":
            result = await self._clear_camera_pipelines(epoch)
            if result is None:
                return {"status": "error", "description": "device reset"}
            if not result:
                return {"status": "error", "description": "camera teardown failed"}
            LOG.info("ResetAIPortStreams cleared all active AI Port camera pipelines")
            return {"status": "ok"}

        if fn == "factoryReset":
            committed, cleanup_ok = await self._factory_reset(generation)
            if not committed:
                return {"status": "error", "description": "connection superseded"}
            if not cleanup_ok:
                return {
                    "status": "error",
                    "description": "camera teardown failed",
                    "_resetCommitted": True,
                }
            return {"status": "ok", "_resetCommitted": True}

        if fn in {"OnvifStreamControl", "UiStreamControl"} and not bool(
            payload.get("streaming", False)
        ):
            dev_id = str(payload.get("deviceID") or "").strip().upper()
            if not dev_id:
                return {"status": "error", "description": "missing deviceID"}
            result = await self._retire_camera(dev_id, epoch)
            if result is None:
                return {"status": "error", "description": "device reset"}
            if not result:
                return {"status": "error", "description": "camera teardown failed"}
            used_points = len(self._cameras) * 3
            LOG.info("AI Port unpaired/stopped ONVIF camera %s (usedPoints=%d)", dev_id, used_points)
            return {"status": "stopped", "usedPoints": used_points}

        if fn == "OnvifStreamControl":
            async with self._cameras_lock:
                if not self._is_current(epoch):
                    return {"status": "error", "description": "device reset"}
                return await self._handle_onvif_stream_control(payload)

        if fn == "UiStreamControl":
            async with self._cameras_lock:
                if not self._is_current(epoch):
                    return {"status": "error", "description": "device reset"}
                return await self._handle_ui_stream_control(payload)

        if fn == "ChangeVideoSettings":
            async with self._cameras_lock:
                if not self._is_current(epoch):
                    return {"status": "error", "description": "device reset"}
                return await self._handle_change_video_settings(payload)

        if fn == "ChangeAudioEventsSettings":
            async with self._cameras_lock:
                if not self._is_current(epoch):
                    return {"status": "error", "description": "device reset"}
                return await self._handle_change_audio_events_settings(payload)

        if fn == "GetRequest":
            return await self._handle_get_request(payload)

        if fn in {"UpdateSmartDetectSettings", "ChangeSmartDetectSettings"}:
            if not self._is_current(epoch):
                return {"status": "error", "description": "device reset"}
            return self._handle_smart_detect_settings(payload)

        if fn == "UpdateFaceDBRequest":
            # Protect pushes Known Faces DB changes to face-capable devices. Matching/naming lives
            # in Protect's ubnt_ai_daemon (we only publish embeddings), so just acknowledge it.
            LOG.debug("AI Port acknowledged UpdateFaceDBRequest")
            return {"status": "ok"}

        if fn == "UpdateUsernamePassword":
            user = payload.get("username")
            pw = payload.get("password")
            hashed_pw = payload.get("hashedPassword")
            if isinstance(user, str) and user:
                if isinstance(pw, str) and pw:
                    cred = await asyncio.to_thread(hash_password_sync, user, pw)
                    async with self._lock:
                        if not self._is_current(epoch):
                            return {"status": "error", "description": "device reset"}
                        self.store.state["credential"] = cred
                        self.store.save()
                    LOG.info("Rotated AI Port management password for user %s", user)
                elif isinstance(hashed_pw, str) and hashed_pw.startswith("$6$"):
                    async with self._lock:
                        if not self._is_current(epoch):
                            return {"status": "error", "description": "device reset"}
                        self.store.state["credential"] = {
                            "username": user,
                            "scheme": "sha512-crypt",
                            "crypt_hash": hashed_pw,
                        }
                        self.store.save()
                    LOG.info("Rotated AI Port management credential (sha512-crypt) for user %s", user)
            return {}

        if fn == "GetSystemStats":
            uptime = max(1, int(time.monotonic() - self._started_at))
            return {
                "cpu": {"averageLoad": 0.15},
                "memory": {"used": 256 * 1024 * 1024, "total": 4 * 1024 * 1024 * 1024},
                "uptime": uptime,
            }

        if fn == "ChangeIspSettings":
            return {
                "aeMode": "auto",
                "brightness": 50,
                "contrast": 50,
                "denoise": 50,
                "hue": 50,
                "irLedLevel": 255,
                "irLedMode": "auto",
                "saturation": 50,
                "sharpness": 50,
                "wdr": 1,
                "flip": 0,
                "mirror": 0,
                "mountPosition": "wall",
                **payload,
            }

        if fn in {
            "ChangeOsdSettings",
            "ChangeSoundLedSettings",
            "ChangeAnalyticsSettings",
            "ChangeEnhancedMotionSettings",
            "ChangeTalkbackSettings",
            "AudioAgentChangeTuning",
            "AnalyticsTest",
            "SmartMotionTest",
            "ManageRecording",
            "NetworkStatus",
            "EnableLogging",
            "StopLogging",
            "SetTimezone",
            "ResetIspSettings",
        }:
            return payload

        LOG.debug("AI Port acknowledging unhandled RPC %s", fn)
        return payload

    async def _factory_reset(self, generation: int | None = None) -> tuple[bool, bool]:
        """Forget the controller link and pairings so Protect can adopt the AI Port again.

        Protect sends ``factoryReset`` when the operator forgets the AI Port. A real
        device wipes its adoption state and reboots; Keystone clears the controller
        link, rotated credential and camera pipelines in place, then waits for a fresh
        ``/api/1.2/manage`` adoption. The MAC is kept so re-adoption reuses the same
        identity instead of leaving a stale controller record behind.
        """
        try:
            async with self._lock:
                if generation is not None and generation != self._adoption_generation:
                    return False, False
                self._resetting = True
                # Publish only after the synchronous save succeeds. A failed write keeps the
                # existing epoch/connection valid so the reader can continue on this socket.
                self.store.clear_adoption()
                self._state_epoch += 1
                self._sessions.clear()
                self.authenticated = False
                self._started_at = time.monotonic()
        except BaseException:
            self._resetting = False
            raise
        cleanup_ok = True
        try:
            cleanup_ok = bool(await self._clear_camera_pipelines())
        except Exception:
            LOG.exception("Post-reset camera cleanup failed; retained for shutdown")
            cleanup_ok = False
        except BaseException:
            self._resetting = False
            raise
        LOG.info("Factory reset requested by Protect: cleared AI Port adoption state and pairings")
        return True, cleanup_ok

    async def _retire_camera_task(self, cam: PairedCameraState) -> None:
        """Stop one camera and unregister it on success; failures stay for retry."""
        key = id(cam)
        await self._stop_camera_pipelines(cam)
        async with self._cameras_lock:
            if self._retiring_cameras.get(key) is cam:
                self._retiring_cameras.pop(key, None)
            if self._retiring_tasks.get(key) is asyncio.current_task():
                self._retiring_tasks.pop(key, None)

    def _ensure_retirement_task_locked(self, cam: PairedCameraState) -> asyncio.Task[None]:
        """Return the one teardown task for this camera; caller holds ``_cameras_lock``."""
        key = id(cam)
        self._retiring_cameras[key] = cam
        task = self._retiring_tasks.get(key)
        if task is None or task.done():
            task = asyncio.create_task(
                self._retire_camera_task(cam),
                name=f"keystone-aiport-retire-{key}",
            )
            self._retiring_tasks[key] = task
        return task

    async def _retire_camera(self, device_id: str, epoch: int | None = None) -> bool | None:
        """Atomically remove a camera and join all of its pending retirements."""
        async with self._cameras_lock:
            if epoch is not None and not self._is_current(epoch):
                return None
            cams: list[PairedCameraState] = []
            active = self._cameras.pop(device_id, None)
            if active is not None:
                cams.append(active)
            for cam in self._retiring_cameras.values():
                if cam.device_id == device_id:
                    cams.append(cam)
            if not cams:
                return True
            tasks = [self._ensure_retirement_task_locked(cam) for cam in cams]
        results = await asyncio.gather(
            *(asyncio.shield(task) for task in tasks), return_exceptions=True
        )
        ok = True
        for result in results:
            if isinstance(result, BaseException):
                ok = False
                if not isinstance(result, asyncio.CancelledError):
                    LOG.error("AI Port camera retirement failed: %s", result)
        return ok

    async def _clear_camera_pipelines(self, epoch: int | None = None) -> bool | None:
        """Stop every paired-camera pipeline; None means the epoch is stale."""
        async with self._cameras_lock:
            if epoch is not None and not self._is_current(epoch):
                return None
            for cam in self._cameras.values():
                self._retiring_cameras[id(cam)] = cam
            self._cameras.clear()
            pending = [
                self._ensure_retirement_task_locked(cam)
                for cam in self._retiring_cameras.values()
            ]
        # Join every teardown task. Shield keeps a canceled waiter from canceling the
        # shared task; gather ensures one failed camera does not skip the others.
        results = await asyncio.gather(
            *(asyncio.shield(task) for task in pending), return_exceptions=True
        )
        ok = True
        for result in results:
            if isinstance(result, BaseException):
                ok = False
                if not isinstance(result, asyncio.CancelledError):
                    LOG.error("AI Port camera retirement failed: %s", result)
        return ok

    async def _handle_ui_stream_control(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Pair a UniFi camera without on-camera AI (Protect's ``UiStreamControl``).

        Instead of a ``streamUrl``, Protect sends its own RTSP restream of the camera as
        ``ip``, ``port`` (7447) and ``uri`` (the stream token); otherwise it is the ONVIF path.
        With ``aiport.restream_tls`` the same token is pulled from Protect's RTSPS restream
        on 7441, so the camera video is encrypted between Protect and Keystone.
        """
        keys = ("ip", "port", "uri")
        source = {k: payload[k] for k in keys} if all(payload.get(k) for k in keys) else None
        if source and not payload.get("streamUrl"):
            host = str(source["ip"])
            if ":" in host:
                host = f"[{host}]"
            if self.config.aiport.restream_tls:
                scheme, port = "rtsps", PROTECT_RTSPS_PORT
            else:
                scheme, port = "rtsp", source["port"]
            payload = {**payload, "streamUrl": f"{scheme}://{host}:{port}/{source['uri']}"}
        reply = await self._handle_onvif_stream_control(
            payload, discover_substream=False
        )
        cam = self._cameras.get(str(payload.get("deviceID") or "").strip().upper())
        if cam is not None and source:
            cam.ui_source = source
        return reply

    async def _handle_onvif_stream_control(
        self, payload: dict[str, Any], *, discover_substream: bool = True
    ) -> dict[str, Any]:
        dev_id = str(payload.get("deviceID") or "").strip().upper()
        if not dev_id:
            return {"status": "error", "description": "missing deviceID"}

        stream_url = str(payload.get("streamUrl") or "")
        if not stream_url:
            return {"status": "error", "description": "missing streamUrl"}

        audio = bool(payload.get("audio", True))
        cam = self._cameras.get(dev_id)
        restore_saved_profile = False
        if cam is None:
            cam = PairedCameraState(device_id=dev_id, stream_url=stream_url)
            self._cameras[dev_id] = cam
            self._prepare_saved_analysis_profile(cam)
            restore_saved_profile = cam.analysis_blocked
        elif cam.stream_url != stream_url or cam.audio != audio or getattr(
            cam.relay, "avc_incompatible", False
        ):
            stream_changed = cam.stream_url != stream_url
            await self._stop_camera_pipelines(cam)
            cam.stream_url = stream_url
            self._clear_substream_state(cam)
            cam.hwaccel_disabled = False
            cam.latest_frame = b""
            cam.latest_frame_at = 0.0
            cam.stream_requested_at = time.monotonic()
            cam.stopping_pipelines = False
            if stream_changed:
                cam.profile_generation += 1
                cam.pairing_session_id = uuid.uuid4().hex
                cam.paired_at = datetime.now(UTC).isoformat()
                cam.profile_discovery_status = "not_requested"
                cam.profile_last_refresh = None
                cam.profile_catalog.clear()
                cam.profile_observed_paired = None
                cam.analysis_output_resolution = None
                cam.analysis_output_measured_at = None
                cam.analysis_frame_times.clear()
            self._prepare_saved_analysis_profile(cam)
            restore_saved_profile = cam.analysis_blocked

        cam.width = int(payload.get("width") or cam.width or 1920)
        cam.height = int(payload.get("height") or cam.height or 1080)
        cam.fps = int(payload.get("fps") or cam.fps or 25)
        cam.audio = audio

        if cam.relay is None:
            cam.relay = self._create_camera_relay(cam)
        cam.relay.start()
        if (
            discover_substream
            and self.config.aiport.substream_discovery
            and not cam.substream_url
            and (cam.substream_task is None or cam.substream_task.done())
        ):
            cam.substream_task = asyncio.create_task(
                self._discover_and_attach_substream(cam, stream_url),
                name=f"keystone-substream-{dev_id}",
            )
        self._ensure_analyzer(cam)
        if restore_saved_profile and (
            cam.analysis_restore_task is None or cam.analysis_restore_task.done()
        ):
            cam.analysis_restore_task = asyncio.create_task(
                self._restore_saved_analysis_profile(cam),
                name=f"keystone-analysis-restore-{dev_id}",
            )
        self._ensure_profile_refresh_supervisor(cam)
        await self._sync_audio_vad(cam)
        used_points = len(self._cameras) * 3
        LOG.info(
            "AI Port paired camera %s (%dx%d@%dfps, audio=%s, usedPoints=%d)",
            dev_id,
            cam.width,
            cam.height,
            cam.fps,
            cam.audio,
            used_points,
        )

        # Schedule EventFeatureFlagsUpdated + EventAIPortStatus after OnvifStreamControl reply
        asyncio.create_task(self._emit_camera_ready(cam))
        return {"status": "started", "usedPoints": used_points}

    async def refresh_onvif_profiles(
        self,
        device_id: str,
        *,
        if_missing: bool = False,
        verify_all: bool = True,
        trigger: str = "manual",
    ) -> bool:
        cam = self._cameras.get(device_id.strip().upper())
        if cam is None:
            return False
        existing = cam.profile_refresh_task
        if existing is not None and existing is not asyncio.current_task() and not existing.done():
            return await asyncio.shield(existing)
        # Publish discovery results and switch settings in the same per-camera
        # serial order. Other cameras and the Protect relay remain independent.
        async with cam.analysis_update_lock:
            return await self._refresh_onvif_profiles_locked(
                device_id, if_missing=if_missing, verify_all=verify_all, trigger=trigger,
            )

    async def _refresh_onvif_profiles_locked(
        self, device_id: str, *, if_missing: bool, verify_all: bool, trigger: str,
    ) -> bool:
        """Refresh ONVIF metadata and verify only new or changed media when requested."""
        dev_id = device_id.strip().upper()
        cam = self._cameras.get(dev_id)
        if cam is None:
            return False
        current_task = asyncio.current_task()
        existing = cam.profile_refresh_task
        if existing is not None and existing is not current_task and not existing.done():
            return await asyncio.shield(existing)

        async with cam.profile_discovery_lock:
            if self._cameras.get(dev_id) is not cam or cam.stopping_pipelines:
                return False
            if if_missing and cam.profile_catalog and not cam.profile_catalog_stale:
                return True
            now = time.monotonic()
            cam.profile_last_refresh_attempt = datetime.now(UTC).isoformat()
            cam.profile_last_refresh_trigger = trigger
            retry_after = 30.0 - (now - cam.profile_last_attempt_mono)
            if cam.profile_last_attempt_mono and retry_after > 0 and trigger == "restore":
                await asyncio.sleep(retry_after)
                if self._cameras.get(dev_id) is not cam or cam.stopping_pipelines:
                    return False
                now = time.monotonic()
            elif cam.profile_last_attempt_mono and retry_after > 0:
                cam.profile_discovery_status = "cooling_down"
                cam.profile_catalog_stale = bool(cam.profile_catalog)
                cam.profile_next_refresh = datetime.fromtimestamp(
                    time.time() + retry_after, UTC
                ).isoformat()
                return False
            while True:
                async with self._profile_global_rate_lock:
                    now = time.monotonic()
                    global_retry_after = 2.0 - (now - self._profile_global_last_attempt_mono)
                    if not self._profile_global_last_attempt_mono or global_retry_after <= 0:
                        self._profile_global_last_attempt_mono = now
                        break
                    if trigger != "restore":
                        cam.profile_discovery_status = "cooling_down"
                        cam.profile_catalog_stale = bool(cam.profile_catalog)
                        cam.profile_next_refresh = datetime.fromtimestamp(
                            time.time() + global_retry_after, UTC
                        ).isoformat()
                        return False
                # A saved selection must get a turn even when several cameras
                # start together. Never hold the global lock during the wait.
                await asyncio.sleep(global_retry_after)
                if self._cameras.get(dev_id) is not cam or cam.stopping_pipelines:
                    return False
            cam.profile_last_attempt_mono = now
            cam.profile_discovery_status = "discovering"
            cam.profile_catalog_stale = bool(cam.profile_catalog)
            refresh_task = current_task
            cam.profile_refresh_task = refresh_task
            generation = cam.profile_generation
            refresh_deadline = time.monotonic() + 60.0
            previous_catalog = list(cam.profile_catalog)
            previous_by_token = {item.profile.token: item for item in previous_catalog}
            stream_url = cam.stream_url
            ffprobe = resolve_ffprobe(self.config.ffmpeg_path)
            catalog: list[OnvifProfileStream] = []
            observed: dict[str, Any] | None = None
            status = "unavailable"
            changes: list[str] = []
            changed_tokens: set[str] = set()
            removed_tokens: set[str] = set()
            try:
                async with self._profile_refresh_semaphore:
                    async with asyncio.timeout(10.0):
                        discovered = await discover_onvif_profiles(stream_url)
                    if not discovered:
                        status = "no_verified_profiles" if not previous_catalog else "unavailable"
                        if previous_catalog:
                            raise RuntimeError("ONVIF returned no usable profiles")
                        catalog = []
                    else:
                        added_tokens = {
                            option.profile.token for option in discovered
                            if option.profile.token not in previous_by_token
                        }
                        removed_tokens = set(previous_by_token) - {
                            option.profile.token for option in discovered
                        }
                        for option in discovered:
                            previous = previous_by_token.get(option.profile.token)
                            if (
                                previous is None
                                or self._profile_media_identity(previous) != self._profile_media_identity(option)
                                or previous.rtsp_url != option.rtsp_url
                            ):
                                changed_tokens.add(option.profile.token)
                        changes.extend(f"added:{token}" for token in sorted(added_tokens))
                        changes.extend(f"changed:{token}" for token in sorted(changed_tokens - added_tokens))
                        changes.extend(f"removed:{token}" for token in sorted(removed_tokens))

                        paired_options = [option for option in discovered if option.matches_paired_stream]
                        paired_reference = paired_options[0] if len(paired_options) == 1 else None
                        old_paired = next(
                            (item for item in previous_catalog if item.matches_paired_stream), None
                        )
                        paired_changed = (
                            verify_all
                            or old_paired is None
                            or old_paired.profile.token in changed_tokens
                            or old_paired.profile.token in removed_tokens
                        )
                        if not paired_changed:
                            observed = cam.profile_observed_paired
                        elif ffprobe and cam.relay is not None:
                            observed = await probe_paired_relay(ffprobe, cam.relay)

                        settings = self._profile_refresh_settings()
                        verify_changed = bool(settings["revalidateChangedProfiles"])
                        measured: dict[str, tuple[dict[str, Any] | None, dict[str, Any] | None]] = {}
                        tasks: dict[asyncio.Task[Any], OnvifProfileStream] = {}

                        async def inspect_profile(
                            option: OnvifProfileStream,
                            timeout: float,
                        ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
                            nonlocal observed
                            if option.matches_paired_stream:
                                decoded_frames = (observed or {}).get("decodedFrames")
                                relay_playable = isinstance(decoded_frames, int) and decoded_frames > 0
                                if not relay_playable and option is paired_reference and ffprobe:
                                    # Verify the uniquely paired ONVIF source when the local
                                    # FLV probe cannot establish playback.
                                    try:
                                        async with self._profile_probe_semaphore:
                                            playback = await verify_rtsp_profile_transport(
                                                ffprobe, self.config.ffmpeg_path, option.rtsp_url,
                                                transport="tcp", timeout=timeout,
                                            )
                                    except (OSError, RuntimeError, TimeoutError):
                                        playback = {
                                            "status": "not_observed", "reason": "paired_rtsp_probe_failed",
                                        }
                                    direct = playback.get("observed")
                                    if playback.get("status") == "playable" and (
                                        not direct or not playback.get("decodedFrames")
                                    ):
                                        playback = {
                                            **playback, "status": "not_observed",
                                            "reason": "no_decoded_frame",
                                        }
                                    elif playback.get("status") == "playable" and direct:
                                        observed = direct
                                        if (
                                            direct.get("width") != option.profile.width
                                            or direct.get("height") != option.profile.height
                                        ):
                                            playback = {
                                                **playback, "status": "incompatible",
                                                "reason": "profile_resolution_mismatch",
                                            }
                                    return observed, playback
                                if relay_playable:
                                    reason = None
                                elif isinstance(decoded_frames, int):
                                    reason = "no_decoded_frame"
                                elif observed is not None:
                                    reason = "decoded_frame_count_unavailable"
                                elif ffprobe is None:
                                    reason = "ffprobe_unavailable"
                                elif cam.relay is None:
                                    reason = "shared_relay_unavailable"
                                elif cam.relay.avc_incompatible:
                                    reason = "shared_relay_codec_incompatible"
                                elif cam.relay.unavailable or not cam.relay.running:
                                    reason = "shared_relay_unavailable"
                                else:
                                    reason = "shared_relay_not_observed"
                                playback = {
                                    "status": "playable" if relay_playable else "not_observed",
                                    "transport": "shared_paired_relay",
                                    "verification": "shared_relay_probe",
                                    "rtspNegotiated": None,
                                    "probeComplete": observed is not None,
                                    "mediaPackets": (observed or {}).get("mediaPackets"),
                                    "keyFrameObserved": (observed or {}).get("keyFrameObserved"),
                                    "decodedFrames": decoded_frames,
                                }
                                if reason is not None:
                                    playback["reason"] = reason
                                return observed, playback
                            if ffprobe is None:
                                return None, {"status": "not_observed", "reason": "ffprobe_unavailable"}
                            async with self._profile_probe_semaphore:
                                playback = await verify_rtsp_profile_transport(
                                    ffprobe,
                                    self.config.ffmpeg_path,
                                    option.rtsp_url,
                                    transport="tcp",
                                    timeout=timeout,
                                )
                            return playback.get("observed"), playback

                        for option in discovered:
                            previous = previous_by_token.get(option.profile.token)
                            unchanged = (
                                previous is not None
                                and self._profile_media_identity(previous) == self._profile_media_identity(option)
                                and previous.rtsp_url == option.rtsp_url
                            )
                            has_playback_evidence = bool(
                                previous is not None
                                and previous.playback is not None
                                and previous.playback.get("status") == "playable"
                                and isinstance(previous.observed, dict)
                                and previous.observed.get("observedAt")
                            )
                            runtime = cam.analysis_reader_input_observed
                            active_observed = bool(
                                unchanged
                                and previous is not None
                                and previous.observed
                                and runtime
                                and runtime.get("profileMatched") is True
                                and runtime.get("analysisGeneration") == cam.analysis_generation
                                and runtime.get("readerGeneration") == cam.analysis_reader_generation
                                and self._analysis_profile_is_active(cam, option.profile.token, time.monotonic())
                            )
                            active_matches = active_observed and all(
                                runtime.get(key) == previous.observed.get(key)
                                for key in ("codec", "width", "height")
                            )
                            if active_observed and not active_matches:
                                changed_tokens.add(option.profile.token)
                                changes.append(f"runtime_changed:{option.profile.token}")
                            # Scheduled metadata refresh can use live evidence to avoid opening
                            # another RTSP connection. It does not refresh probe evidence or
                            # authorize a new selection.
                            if (
                                not verify_all and unchanged
                                and (not active_observed or active_matches)
                                and (has_playback_evidence or active_matches)
                            ):
                                measured[option.profile.token] = (previous.observed, previous.playback)
                            elif not verify_all and not verify_changed and not unchanged:
                                measured[option.profile.token] = (None, None)
                            else:
                                remaining = refresh_deadline - time.monotonic() - 1.0
                                if remaining <= 0:
                                    measured[option.profile.token] = (None, None)
                                    continue
                                timeout = min(
                                    float(settings["profileVerificationTimeoutSeconds"]),
                                    remaining,
                                )
                                task = asyncio.create_task(inspect_profile(option, timeout))
                                tasks[task] = option

                        if tasks:
                            remaining = max(0.01, refresh_deadline - time.monotonic())
                            results = await asyncio.wait_for(
                                asyncio.gather(*tasks, return_exceptions=True),
                                timeout=remaining,
                            )
                            for task, result in zip(tasks, results, strict=True):
                                if not isinstance(result, BaseException):
                                    measured[tasks[task].profile.token] = result

                        # A failed revalidation must not erase the last successful evidence for
                        # an unchanged profile. Keep that evidence explicitly stale so it remains
                        # visible for diagnosis but cannot authorize a new analysis switch.
                        for option in discovered:
                            token = option.profile.token
                            current_observed, current_playback = measured.get(token, (None, None))
                            if current_playback and current_playback.get("status") == "playable":
                                continue
                            previous = previous_by_token.get(token)
                            if (
                                previous is None
                                or previous.playback is None
                                or previous.observed is None
                                or not (
                                    previous.playback.get("status") == "playable"
                                    or previous.playback.get("cachedEvidenceStale") is True
                                )
                                or self._profile_media_identity(previous) != self._profile_media_identity(option)
                                or previous.rtsp_url != option.rtsp_url
                            ):
                                if token not in measured:
                                    measured[token] = (None, None)
                                continue
                            stale_playback = dict(current_playback or {
                                "status": "not_observed",
                                "reason": "revalidation_failed",
                            })
                            # The latest attempt and the last successful observation have
                            # independent lifetimes. Never authorize a switch from this cache.
                            stale_playback["cachedStatus"] = "playable"
                            stale_playback["cachedEvidenceStale"] = True
                            stale_playback["cachedObservedAt"] = previous.observed.get("observedAt")
                            measured[token] = (previous.observed, stale_playback)

                        for option in discovered:
                            previous = previous_by_token.get(option.profile.token)
                            current_observed, current_playback = measured.get(
                                option.profile.token, (None, None)
                            )
                            if not current_playback or current_playback.get("status") != "playable":
                                continue
                            if previous is None or not current_observed or not previous.observed:
                                continue
                            if self._profile_observed_identity(previous.observed) != self._profile_observed_identity(current_observed):
                                changed_tokens.add(option.profile.token)
                                if f"observed_changed:{option.profile.token}" not in changes:
                                    changes.append(f"observed_changed:{option.profile.token}")

                        catalog = [
                            self._measured_profile_option(
                                option,
                                measured.get(option.profile.token, (None, None)),
                                paired_reference,
                                observed,
                            )
                            for option in discovered
                        ]
                        complete = bool(catalog) and all(
                            option.playback is not None
                            and option.playback.get("probeComplete") is True
                            and option.playback.get("status") in {"playable", "incompatible"}
                            for option in catalog
                        )
                        status = "ready" if complete else "partial"

                if self._cameras.get(dev_id) is not cam or cam.profile_generation != generation:
                    return False
                selected_token = cam.analysis_profile_token if cam.analysis_mode == "profile" else None
                selected_changed = bool(
                    selected_token and (selected_token in removed_tokens or selected_token in changed_tokens)
                )
                old_selected = previous_by_token.get(selected_token) if selected_token else None
                new_by_token = {item.profile.token: item for item in catalog}
                new_selected = new_by_token.get(selected_token) if selected_token else None
                # Initial discovery of a saved selection is not a change to an
                # active reader. The restore transaction still validates it.
                initial_restore = (
                    cam.analysis_blocked
                    and cam.analysis_status == "revalidating"
                    and old_selected is None
                )
                active_profile_invalidated = (
                    selected_changed
                    and not initial_restore
                    and not self._active_profile_change_is_safe(cam, old_selected, new_selected)
                )
                if active_profile_invalidated:
                    async with cam.analysis_switch_lock:
                        if (
                            self._cameras.get(dev_id) is cam
                            and cam.analysis_mode == "profile"
                            and cam.analysis_profile_token == selected_token
                        ):
                            cam.analysis_generation += 1
                            cam.analysis_blocked = True
                            cam.analysis_status = "failed"
                            cam.analysis_failure = "selected_profile_changed_requires_review"
                            cam.analysis_switch_failure = "selected_profile_changed_requires_review"
                            cam.analysis_ready_event.clear()
                    analyzer_task = cam.analyzer_task
                    cam.analyzer_task = None
                    if analyzer_task is not None and analyzer_task is not asyncio.current_task():
                        analyzer_task.cancel()
                        await join_cancelled_task(analyzer_task)

                cam.profile_catalog = catalog
                cam.profile_observed_paired = observed
                cam.profile_discovery_status = status
                cam.profile_last_refresh = datetime.now(UTC).isoformat()
                cam.profile_catalog_stale = False
                cam.profile_refresh_changes = changes
                return True
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if self._cameras.get(dev_id) is cam and cam.profile_generation == generation:
                    cam.profile_discovery_status = status if status == "no_verified_profiles" else "unavailable"
                    cam.profile_catalog_stale = bool(previous_catalog)
                    cam.profile_refresh_changes = changes
                LOG.warning(
                    "AI Port ONVIF profile refresh failed for %s (%s)",
                    dev_id,
                    type(exc).__name__,
                )
                return False
            finally:
                if cam.profile_refresh_task is refresh_task:
                    cam.profile_refresh_task = None

    @staticmethod
    def _profile_media_identity(option: OnvifProfileStream) -> tuple[Any, ...]:
        profile = option.profile
        return (
            profile.token,
            profile.source_token,
            profile.source_config_token,
            profile.encoding.casefold(),
            profile.width,
            profile.height,
            profile.fps,
            profile.bitrate_kbps,
            profile.has_audio,
            profile.source_bounds,
            profile.source_rotation,
            profile.source_mirror,
        )

    @staticmethod
    def _profile_observed_identity(observed: dict[str, Any]) -> tuple[Any, ...]:
        return tuple(
            observed.get(key)
            for key in (
                "codec", "width", "height", "sampleAspectRatio", "displayAspectRatio",
                "fps", "bitrateKbps",
            )
        )

    @staticmethod
    def _active_profile_change_is_safe(
        cam: PairedCameraState,
        previous: OnvifProfileStream | None,
        refreshed: OnvifProfileStream | None,
    ) -> bool:
        """Keep a live reader only when its locator, source binding and view are unchanged."""
        if previous is None or refreshed is None:
            return False
        old_profile = previous.profile
        new_profile = refreshed.profile
        return bool(
            previous.rtsp_url == refreshed.rtsp_url
            and new_profile.source_token == cam.analysis_source_token
            and new_profile.source_config_token == cam.analysis_source_config_token
            and (
                old_profile.source_bounds,
                old_profile.source_rotation,
                old_profile.source_mirror,
            )
            == (
                new_profile.source_bounds,
                new_profile.source_rotation,
                new_profile.source_mirror,
            )
            and refreshed.playback is not None
            and refreshed.playback.get("status") == "playable"
            and refreshed.view_compatible is True
            and AiPortService._profile_observed_geometry(previous.observed)
            == AiPortService._profile_observed_geometry(refreshed.observed)
        )

    @staticmethod
    def _profile_observed_geometry(observed: dict[str, Any] | None) -> tuple[Any, ...] | None:
        if not isinstance(observed, dict):
            return None
        return tuple(
            observed.get(key)
            for key in ("codec", "width", "height", "sampleAspectRatio", "displayAspectRatio")
        )

    @staticmethod
    def _measured_profile_option(
        option: OnvifProfileStream,
        measurement: tuple[dict[str, Any] | None, dict[str, Any] | None],
        paired_reference: OnvifProfileStream | None,
        paired_observed: dict[str, Any] | None,
    ) -> OnvifProfileStream:
        observed, playback = measurement
        if paired_reference is None:
            compatible, compatibility_reason = None, "paired_profile_unavailable"
        elif option.profile.token == paired_reference.profile.token and option.matches_paired_stream:
            compatible, compatibility_reason = True, "paired_profile_identity"
        else:
            compatible, compatibility_reason = profile_view_compatibility_result(
                option.profile,
                paired_reference.profile,
                observed,
                paired_observed,
            )
        return OnvifProfileStream(
            option.profile,
            option.rtsp_url,
            option.matches_paired_stream,
            observed=observed,
            playback=playback,
            view_compatible=compatible,
            view_compatibility_reason=compatibility_reason,
        )

    @staticmethod
    def _profile_public_status(option: OnvifProfileStream) -> str:
        if option.playback is None:
            return "discovered"
        playback_status = option.playback.get("status")
        if playback_status in {"not_observed", "failed", "incompatible"}:
            return str(playback_status)
        if playback_status != "playable":
            return "incompatible"
        if option.view_compatible is False:
            return "incompatible"
        if option.view_compatible is not True:
            return "source_matched"
        return "playable"

    @staticmethod
    def _profile_source_matched(cam: PairedCameraState, option: OnvifProfileStream) -> bool:
        token = option.profile.source_token
        paired = [item for item in cam.profile_catalog if item.matches_paired_stream]
        return bool(
            token
            and len(paired) == 1
            and paired[0].profile.source_token == token
        )

    def _profile_refresh_settings(self) -> dict[str, Any]:
        configured = self._analysis_defaults
        aiport = self.config.aiport
        return {
            "refreshProfilesOnStartup": configured.get(
                "refreshProfilesOnStartup", aiport.refresh_profiles_on_startup
            ),
            "automaticProfileRefresh": configured.get(
                "automaticProfileRefresh", aiport.automatic_profile_refresh
            ),
            "profileRefreshIntervalSeconds": configured.get(
                "profileRefreshIntervalSeconds", aiport.profile_refresh_interval_seconds
            ),
            "profileVerificationTimeoutSeconds": configured.get(
                "profileVerificationTimeoutSeconds", aiport.profile_verification_timeout_seconds
            ),
            "analysisActivationTimeoutSeconds": configured.get(
                "analysisActivationTimeoutSeconds", aiport.analysis_activation_timeout_seconds
            ),
            "revalidateChangedProfiles": configured.get(
                "revalidateChangedProfiles", aiport.revalidate_changed_profiles
            ),
        }

    def _ensure_profile_refresh_supervisor(self, cam: PairedCameraState) -> None:
        settings = self._profile_refresh_settings()
        if not settings["refreshProfilesOnStartup"] and not settings["automaticProfileRefresh"]:
            return
        task = cam.profile_auto_refresh_task
        if task is not None and not task.done():
            return
        cam.profile_auto_refresh_task = asyncio.create_task(
            self._profile_refresh_supervisor(cam),
            name=f"keystone-profile-refresh-{cam.device_id}",
        )

    def _launch_profile_refresh(
        self,
        cam: PairedCameraState,
        *,
        if_missing: bool = False,
        verify_all: bool = True,
        trigger: str,
    ) -> asyncio.Task[bool]:
        task = cam.profile_refresh_task
        if task is not None and not task.done():
            return task
        task = asyncio.create_task(
            self.refresh_onvif_profiles(
                cam.device_id,
                if_missing=if_missing,
                verify_all=verify_all,
                trigger=trigger,
            ),
            name=f"keystone-profile-refresh-{trigger}-{cam.device_id}",
        )
        cam.profile_refresh_task = task
        return task

    async def _profile_refresh_supervisor(self, cam: PairedCameraState) -> None:
        self._profile_refresh_schedule_sequence += 1
        stagger = (self._profile_refresh_schedule_sequence % 4) * 2.5
        retry_delay = 30.0
        try:
            if stagger:
                await asyncio.sleep(stagger)
            settings = self._profile_refresh_settings()
            if settings["refreshProfilesOnStartup"]:
                refresh_task = self._launch_profile_refresh(
                    cam,
                    if_missing=True,
                    verify_all=True,
                    trigger="startup",
                )
                await asyncio.shield(refresh_task)
            while (
                self._cameras.get(cam.device_id) is cam
                and not cam.stopping_pipelines
            ):
                settings = self._profile_refresh_settings()
                if not settings["automaticProfileRefresh"]:
                    return
                interval = int(settings["profileRefreshIntervalSeconds"])
                failed = cam.profile_discovery_status in {
                    "unavailable", "no_verified_profiles", "cooling_down"
                }
                delay = min(retry_delay, interval) if failed else interval
                cam.profile_next_refresh = datetime.fromtimestamp(
                    time.time() + delay, UTC
                ).isoformat()
                await asyncio.sleep(delay)
                if self._cameras.get(cam.device_id) is not cam or cam.stopping_pipelines:
                    return
                cam.profile_next_refresh = None
                refresh_task = self._launch_profile_refresh(
                    cam,
                    verify_all=False,
                    trigger="scheduled",
                )
                await asyncio.shield(refresh_task)
                if cam.profile_discovery_status in {
                    "unavailable", "no_verified_profiles", "cooling_down"
                }:
                    retry_delay = min(interval, retry_delay * 2)
                else:
                    retry_delay = 30.0
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            LOG.warning(
                "ONVIF profile refresh supervisor stopped camSuffix=%s errorType=%s",
                cam.device_id[-4:], type(exc).__name__,
            )
        finally:
            if cam.profile_auto_refresh_task is asyncio.current_task():
                cam.profile_auto_refresh_task = None

    def schedule_onvif_profile_refresh(self, device_id: str) -> bool:
        dev_id = device_id.strip().upper()
        cam = self._cameras.get(dev_id)
        if cam is None or cam.stopping_pipelines:
            return False
        existing = cam.profile_refresh_task
        if existing is not None and not existing.done():
            return True
        cam.profile_discovery_status = "queued"
        cam.profile_last_refresh_trigger = "manual"
        cam.profile_catalog_stale = bool(cam.profile_catalog)
        self._launch_profile_refresh(cam, verify_all=True, trigger="manual")
        return True

    @classmethod
    def _profile_eligibility_reason(
        cls, cam: PairedCameraState, option: OnvifProfileStream
    ) -> str | None:
        if cam.profile_catalog_stale:
            return "profile_catalog_stale"
        if not cls._profile_source_matched(cam, option):
            return "source_token_mismatch"
        if (option.playback or {}).get("cachedEvidenceStale") is True:
            return "media_evidence_stale"
        playback_status = (option.playback or {}).get("status")
        if playback_status != "playable":
            return str((option.playback or {}).get("reason") or playback_status or "playback_not_verified")
        if option.view_compatible is not True:
            return option.view_compatibility_reason or "view_compatibility_unproven"
        return None

    def _load_analysis_profiles(self) -> dict[str, dict[str, Any]]:
        try:
            raw = json.loads(self._analysis_profile_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, json.JSONDecodeError):
            LOG.warning("Ignoring unreadable analysis profile settings")
            return {}
        if (
            not isinstance(raw, dict)
            or isinstance(raw.get("version"), bool)
            or not isinstance(raw.get("version"), int)
            or raw.get("version") not in {1, 2}
            or not isinstance(raw.get("cameras"), dict)
        ):
            LOG.warning("Ignoring unsupported analysis profile settings")
            return {}
        self._analysis_defaults = self._validate_analysis_defaults(raw.get("defaults", {}))
        valid: dict[str, dict[str, Any]] = {}
        for device_id, entry in raw["cameras"].items():
            if not isinstance(device_id, str) or not re.fullmatch(r"[0-9A-F]{12}", device_id):
                continue
            if not isinstance(entry, dict):
                continue
            profile_token = entry.get("profileToken")
            source_token = entry.get("sourceToken")
            source_config_token = entry.get("sourceConfigToken")
            fps = entry.get("detectFps")
            width = entry.get("maxWidth")
            snapshot_width = entry.get("snapshotMaxWidth")
            package_enabled = entry.get("packageEnabled")
            lpr_provider = entry.get("lprProvider")
            friendly_name = entry.get("name")
            if profile_token is not None and (not isinstance(profile_token, str) or not profile_token or len(profile_token) > 128):
                continue
            if source_token is not None and (
                not isinstance(source_token, str) or not source_token or len(source_token) > 128
            ):
                continue
            if profile_token is not None and (not isinstance(source_token, str) or not source_token):
                continue
            if source_config_token is not None and (
                not isinstance(source_config_token, str)
                or not source_config_token
                or len(source_config_token) > 128
            ):
                continue
            if fps is not None and (isinstance(fps, bool) or not isinstance(fps, (float, int)) or not 0.1 <= fps <= 30):
                continue
            if width is not None and (isinstance(width, bool) or not isinstance(width, int) or width < 320 or width > 7680 or width % 2):
                continue
            if snapshot_width is not None and (
                isinstance(snapshot_width, bool)
                or not isinstance(snapshot_width, int)
                or snapshot_width < 0
                or snapshot_width > 7680
                or (snapshot_width and snapshot_width < 320)
                or snapshot_width % 2
            ):
                continue
            if package_enabled is not None and not isinstance(package_enabled, bool):
                continue
            if lpr_provider is not None and (
                not isinstance(lpr_provider, str)
                or lpr_provider not in {"native", "disabled"}
            ):
                continue
            if friendly_name is not None and (
                not isinstance(friendly_name, str)
                or not friendly_name.strip()
                or len(friendly_name.strip()) > 64
                or not friendly_name.isprintable()
            ):
                continue
            clean_entry: dict[str, Any] = {
                "profileToken": profile_token,
                "sourceToken": source_token,
                "sourceConfigToken": source_config_token,
                "detectFps": float(fps) if fps is not None else None,
                "maxWidth": width,
            }
            if snapshot_width is not None:
                clean_entry["snapshotMaxWidth"] = snapshot_width
            if package_enabled is not None:
                clean_entry["packageEnabled"] = package_enabled
            if lpr_provider is not None:
                clean_entry["lprProvider"] = lpr_provider
            if friendly_name is not None:
                clean_entry["name"] = friendly_name.strip()
            media = self._clean_profile_media(entry.get("profileMedia"))
            if profile_token and media:
                clean_entry["profileMedia"] = media
            view = self._clean_profile_view(entry.get("profileView"))
            if profile_token and view:
                clean_entry["profileView"] = view
            valid[device_id] = clean_entry
        return valid

    @staticmethod
    def _clean_profile_media(value: Any) -> dict[str, Any]:
        """Keep only non-secret, bounded media properties in saved settings."""
        if not isinstance(value, dict):
            return {}
        codec = str(value.get("codec") or "").lower().replace(".", "")
        codec = {"avc": "h264", "avc1": "h264", "h265": "hevc"}.get(codec, codec)
        width, height = value.get("width"), value.get("height")
        if (
            codec not in {"h264", "hevc"}
            or type(width) is not int or not 1 <= width <= 16384
            or type(height) is not int or not 1 <= height <= 16384
        ):
            return {}
        result: dict[str, Any] = {"codec": codec, "width": width, "height": height}
        for key in ("sampleAspectRatio", "displayAspectRatio"):
            ratio = value.get(key)
            if isinstance(ratio, str) and re.fullmatch(r"[1-9]\d{0,5}:[1-9]\d{0,5}", ratio):
                result[key] = ratio
        return result

    @staticmethod
    def _clean_profile_view(value: Any) -> dict[str, Any]:
        if not isinstance(value, dict):
            return {}
        result: dict[str, Any] = {}
        bounds = value.get("bounds")
        if (
            isinstance(bounds, (list, tuple)) and len(bounds) == 4
            and all(type(item) is int and -16384 <= item <= 16384 for item in bounds)
        ):
            result["bounds"] = list(bounds)
        rotation = value.get("rotation")
        if type(rotation) is int and rotation in {0, 90, 180, 270}:
            result["rotation"] = rotation
        mirror = value.get("mirror")
        if isinstance(mirror, str) and mirror.lower() in {"on", "off", "true", "false"}:
            result["mirror"] = mirror.lower()
        return result

    @classmethod
    def _profile_view_settings(cls, option: OnvifProfileStream) -> dict[str, Any]:
        profile = option.profile
        return cls._clean_profile_view({
            "bounds": profile.source_bounds,
            "rotation": profile.source_rotation,
            "mirror": profile.source_mirror,
        })

    @staticmethod
    def _validate_analysis_defaults(raw: Any) -> dict[str, Any]:
        if not isinstance(raw, dict):
            return {}
        valid: dict[str, Any] = {}
        fps = raw.get("detectFps")
        if isinstance(fps, (float, int)) and not isinstance(fps, bool) and 0.1 <= fps <= 30:
            valid["detectFps"] = float(fps)
        width = raw.get("maxWidth")
        if isinstance(width, int) and not isinstance(width, bool) and 320 <= width <= 7680 and width % 2 == 0:
            valid["maxWidth"] = width
        snapshot_width = raw.get("snapshotMaxWidth")
        if (
            isinstance(snapshot_width, int)
            and not isinstance(snapshot_width, bool)
            and (snapshot_width == 0 or 320 <= snapshot_width <= 7680)
            and snapshot_width % 2 == 0
        ):
            valid["snapshotMaxWidth"] = snapshot_width
        package_enabled = raw.get("packageEnabled")
        if isinstance(package_enabled, bool):
            valid["packageEnabled"] = package_enabled
        lpr_provider = raw.get("lprProvider")
        if isinstance(lpr_provider, str) and lpr_provider in {"native", "disabled"}:
            valid["lprProvider"] = lpr_provider
        for key in (
            "refreshProfilesOnStartup",
            "automaticProfileRefresh",
            "revalidateChangedProfiles",
        ):
            value = raw.get(key)
            if isinstance(value, bool):
                valid[key] = value
        interval = raw.get("profileRefreshIntervalSeconds")
        if isinstance(interval, int) and not isinstance(interval, bool) and 60 <= interval <= 86_400:
            valid["profileRefreshIntervalSeconds"] = interval
        for key in ("profileVerificationTimeoutSeconds", "analysisActivationTimeoutSeconds"):
            value = raw.get(key)
            if isinstance(value, int) and not isinstance(value, bool) and 5 <= value <= 60:
                valid[key] = value
        return valid

    def _write_analysis_profiles(
        self,
        settings: dict[str, dict[str, Any]],
        defaults: dict[str, Any] | None = None,
    ) -> None:
        self._analysis_profile_path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(
            {
                "version": 2,
                "defaults": self._analysis_defaults if defaults is None else defaults,
                "cameras": settings,
            },
            sort_keys=True,
            indent=2,
        )
        fd, temp_path = tempfile.mkstemp(
            prefix=".analysis-profiles-", suffix=".tmp", dir=self._analysis_profile_path.parent
        )
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_path, self._analysis_profile_path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(temp_path)
            raise

    async def _save_analysis_profile_setting(
        self,
        device_id: str,
        *,
        profile_token: str | None,
        source_token: str | None,
        source_config_token: str | None,
        detect_fps: float | None,
        max_width: int | None,
        camera_settings: dict[str, Any] | None = None,
        profile_media: dict[str, Any] | None = None,
        profile_view: dict[str, Any] | None = None,
    ) -> None:
        async with self._analysis_profile_lock:
            updated = dict(self._analysis_profiles)
            entry: dict[str, Any] = dict(updated.get(device_id, {}))
            if profile_token is None or entry.get("profileToken") != profile_token:
                entry.pop("profileMedia", None)
                entry.pop("profileView", None)
            if profile_token and (media := self._clean_profile_media(profile_media)):
                entry["profileMedia"] = media
            if profile_token and (view := self._clean_profile_view(profile_view)):
                entry["profileView"] = view
            for key, value in (
                ("profileToken", profile_token),
                ("sourceToken", source_token),
                ("sourceConfigToken", source_config_token),
                ("detectFps", detect_fps),
                ("maxWidth", max_width),
            ):
                if value is None:
                    entry.pop(key, None)
                else:
                    entry[key] = value
            for key, value in (camera_settings or {}).items():
                if value is None:
                    entry.pop(key, None)
                else:
                    entry[key] = value
            if entry:
                updated[device_id] = entry
            else:
                updated.pop(device_id, None)
            if updated == self._analysis_profiles:
                return
            # Keep the disk write and in-memory update in one non-yielding section so
            # cancellation cannot persist a setting while leaving the old reader active.
            self._write_analysis_profiles(updated)
            self._analysis_profiles = updated

    async def _restore_analysis_profile_entry(
        self, device_id: str, entry: dict[str, Any]
    ) -> None:
        """Restore the exact prior persisted camera entry after a stale commit check."""
        async with self._analysis_profile_lock:
            updated = dict(self._analysis_profiles)
            if entry:
                updated[device_id] = dict(entry)
            else:
                updated.pop(device_id, None)
            if updated == self._analysis_profiles:
                return
            self._write_analysis_profiles(updated)
            self._analysis_profiles = updated

    async def update_analysis_defaults(self, request: dict[str, Any]) -> dict[str, Any]:
        allowed = {
            "detectFps", "maxWidth", "snapshotMaxWidth", "packageEnabled", "lprProvider",
            "refreshProfilesOnStartup", "automaticProfileRefresh", "profileRefreshIntervalSeconds",
            "profileVerificationTimeoutSeconds", "analysisActivationTimeoutSeconds",
            "revalidateChangedProfiles",
        }
        if set(request) - allowed:
            raise ValueError("Unsupported global analysis setting")
        normalized: dict[str, Any] = {}
        for key, value in request.items():
            if value is None:
                normalized[key] = None
            elif key == "detectFps" and (
                not isinstance(value, (int, float))
                or isinstance(value, bool)
                or not 0.1 <= value <= 30
            ):
                raise ValueError("detectFps must be between 0.1 and 30")
            elif key in {"maxWidth", "snapshotMaxWidth"} and (
                not isinstance(value, int)
                or isinstance(value, bool)
                or value < (0 if key == "snapshotMaxWidth" else 320)
                or value > 7680
                or value % 2
                or (key == "snapshotMaxWidth" and value != 0 and value < 320)
            ):
                raise ValueError(f"{key} must be an even value in its supported range")
            elif key == "packageEnabled" and not isinstance(value, bool):
                raise ValueError("packageEnabled must be a boolean or null")
            elif key == "lprProvider" and (
                not isinstance(value, str) or value not in {"native", "disabled"}
            ):
                raise ValueError("lprProvider must be native or disabled")
            elif key in {
                "refreshProfilesOnStartup", "automaticProfileRefresh", "revalidateChangedProfiles"
            } and not isinstance(value, bool):
                raise ValueError(f"{key} must be a boolean")
            elif key == "profileRefreshIntervalSeconds" and (
                not isinstance(value, int) or isinstance(value, bool) or not 60 <= value <= 86_400
            ):
                raise ValueError("profileRefreshIntervalSeconds must be between 60 and 86400")
            elif key in {"profileVerificationTimeoutSeconds", "analysisActivationTimeoutSeconds"} and (
                not isinstance(value, int) or isinstance(value, bool) or not 5 <= value <= 60
            ):
                raise ValueError(f"{key} must be between 5 and 60")
            else:
                normalized[key] = float(value) if key == "detectFps" else value
        if normalized.get("packageEnabled") is True and not self.package_advertised:
            raise ValueError("Package detection is not enabled for this Keystone instance")
        if normalized.get("lprProvider") == "native" and not self.lpr_advertised:
            raise ValueError("Native LPR is not enabled for this Keystone instance")

        async with self._analysis_profile_lock:
            previous = dict(self._analysis_defaults)
            updated = dict(previous)
            for key, value in normalized.items():
                if value is None:
                    updated.pop(key, None)
                else:
                    updated[key] = value
            if updated == previous:
                return {"ok": True, "unchanged": True, "defaults": dict(updated)}
            self._write_analysis_profiles(self._analysis_profiles, updated)
            self._analysis_defaults = updated

        if "lprProvider" in normalized:
            for cam in tuple(self._cameras.values()):
                if cam.lpr_provider_override is None:
                    self._refresh_tracker_types(cam)

        refresh_settings = {
            "refreshProfilesOnStartup", "automaticProfileRefresh", "profileRefreshIntervalSeconds"
        } & set(normalized)
        if refresh_settings:
            for cam in tuple(self._cameras.values()):
                task = cam.profile_auto_refresh_task
                if task is not None and not task.done():
                    task.cancel()
                    await join_cancelled_task(task)
                cam.profile_next_refresh = None
                self._ensure_profile_refresh_supervisor(cam)

        restart_fields = {"detectFps", "maxWidth", "snapshotMaxWidth"} & set(normalized)
        tasks: list[asyncio.Task[tuple[str, bool]]] = []
        for cam in tuple(self._cameras.values()):
            fields = {
                "detectFps": cam.analysis_detect_fps,
                "maxWidth": cam.analysis_max_width,
                "snapshotMaxWidth": cam.analysis_snapshot_max_width,
            }
            affected = False
            for field_name in restart_fields:
                if fields[field_name] is not None:
                    continue
                fallback = {
                    "detectFps": self.config.aiport.detect_fps,
                    "maxWidth": self.config.aiport.analyze_max_width,
                    "snapshotMaxWidth": self.config.aiport.snapshot_max_width,
                }[field_name]
                before = previous.get(field_name, fallback)
                after = updated.get(field_name, fallback)
                if before != after:
                    affected = True
            if affected:
                tasks.append(asyncio.create_task(self._restart_analysis_reader_for_settings(cam)))
        restarted = await asyncio.gather(*tasks)
        return {
            "ok": True,
            "defaults": dict(updated),
            "restartedCameras": [camera_id for camera_id, did_restart in restarted if did_restart],
        }

    async def _restart_analysis_reader_for_settings(
        self, cam: PairedCameraState
    ) -> tuple[str, bool]:
        async with cam.analysis_update_lock:
            if self._cameras.get(cam.device_id) is not cam or cam.stopping_pipelines:
                return cam.device_id, False
            task = cam.analyzer_task
            if task is None or task.done():
                return cam.device_id, False
            async with cam.analysis_switch_lock:
                cam.analysis_generation += 1
                cam.analyzer_task = None
            task.cancel()
            await join_cancelled_task(task)
            cam.analysis_frame_times.clear()
            cam.analysis_status = "starting"
            self._ensure_analyzer(cam)
            return cam.device_id, True

    def _create_analysis_relay(self, cam: PairedCameraState, rtsp_url: str) -> FlvStreamRelay:
        validate_profile_rtsp_url(rtsp_url)
        verify_profile_media_tools(
            self.config.ffmpeg_path,
            ffprobe_path=resolve_ffprobe(self.config.ffmpeg_path),
        )
        relay_box: list[FlvStreamRelay] = []

        def local_consumers_wanted() -> bool:
            return bool(
                relay_box
                and (
                    cam.analysis_relay is relay_box[0]
                    or cam.analysis_candidate_relay is relay_box[0]
                    or cam.analysis_fallback_relay is relay_box[0]
                )
                and cam.analyzer_task is not None
                and not cam.analyzer_task.done()
            )

        relay = FlvStreamRelay(
            ffmpeg_path=self.config.ffmpeg_path,
            device_id=cam.device_id,
            rtsp_url=rtsp_url,
            hardened_profile=True,
            include_audio=False,
            audio_header_timeout=self.config.aiport.flv_audio_header_timeout,
            client_ssl_context=self._client_ssl,
            expected_fingerprint=self.expected_fingerprint,
            clock_offset_ms=lambda: self._clock_offset_ms,
            camera_clock=False,
            local_consumers_wanted=local_consumers_wanted,
        )
        relay_box.append(relay)
        return relay

    def _prepare_saved_analysis_profile(self, cam: PairedCameraState) -> None:
        saved = self._analysis_profiles.get(cam.device_id, {})
        cam.analysis_detect_fps = saved.get("detectFps")
        cam.analysis_max_width = saved.get("maxWidth")
        cam.analysis_snapshot_max_width = saved.get("snapshotMaxWidth")
        cam.package_detection_override = saved.get("packageEnabled")
        cam.lpr_provider_override = saved.get("lprProvider")
        cam.friendly_name_override = saved.get("name")
        profile_token = saved.get("profileToken")
        cam.analysis_profile_token = profile_token
        cam.analysis_source_token = saved.get("sourceToken")
        cam.analysis_source_config_token = saved.get("sourceConfigToken")
        if profile_token:
            # A persisted selection never starts until this pairing revalidates its source token.
            cam.analysis_mode = "profile"
            cam.analysis_blocked = True
            cam.analysis_status = "revalidating"
            cam.analysis_failure = None
        else:
            cam.analysis_mode = "follow_protect"
            cam.analysis_blocked = False
            cam.analysis_status = "active"

    async def _restore_saved_analysis_profile(self, cam: PairedCameraState) -> None:
        device_id = cam.device_id
        generation = cam.profile_generation
        expected = dict(self._analysis_profiles.get(device_id, {}))
        token = expected.get("profileToken")
        if not token:
            return
        retry_delay = 2.0

        def still_current() -> bool:
            return (
                self._cameras.get(device_id) is cam
                and cam.profile_generation == generation
                and not cam.stopping_pipelines
                and self._analysis_profiles.get(device_id, {}) == expected
            )

        try:
            while still_current():
                refreshed = await self.refresh_onvif_profiles(
                    device_id, if_missing=retry_delay == 2.0, trigger="restore"
                )
                if not still_current():
                    return
                option = next(
                    (item for item in cam.profile_catalog if item.profile.token == token), None
                )
                if refreshed and option is not None and (
                    option.profile.source_token != expected.get("sourceToken")
                    or option.profile.source_config_token != expected.get("sourceConfigToken")
                    or option.view_compatibility_reason in {
                        "source_token_mismatch", "source_view_mismatch", "display_aspect_mismatch",
                    }
                ):
                    cam.analysis_status = "failed"
                    cam.analysis_failure = "saved_profile_failed_revalidation"
                    cam.analysis_blocked = True
                    return
                if refreshed and option is None and cam.profile_catalog:
                    cam.analysis_status = "failed"
                    cam.analysis_failure = "saved_profile_removed"
                    cam.analysis_blocked = True
                    return
                if (
                    refreshed and option is not None
                    and (option.playback or {}).get("status") == "playable"
                    and option.view_compatible is True
                ):
                    try:
                        await self.update_analysis_profile(
                            {
                                "deviceId": device_id,
                                "profileToken": token,
                                "detectFps": expected.get("detectFps"),
                                "maxWidth": expected.get("maxWidth"),
                            },
                            restoring=True,
                            restore_expected=expected,
                        )
                        return
                    except ValueError:
                        if cam.analysis_switch_failure not in {
                            "candidate_rtsp_verification_failed",
                            "candidate_reader_first_frame_timeout",
                            "analysis_reader_first_frame_timeout",
                            "analysis_reader_start_failed",
                            "analysis_reader_exited_before_first_frame",
                            "analysis_consumer_completion_timeout",
                        }:
                            raise
                cam.analysis_status = "revalidating"
                cam.analysis_failure = "saved_profile_restore_retrying"
                cam.analysis_blocked = True
                await asyncio.sleep(retry_delay)
                retry_delay = min(60.0, retry_delay * 2)
        except asyncio.CancelledError:
            raise
        except (ValueError, OSError):
            if still_current():
                cam.analysis_status = "failed"
                cam.analysis_failure = "saved_profile_restore_failed"
                cam.analysis_blocked = True

    async def start_analysis_profile_update(self, request: dict[str, Any]) -> dict[str, Any]:
        """Queue a bounded profile transaction so reverse proxies need not hold the request."""
        device_id = normalize_camera_id(str(request.get("deviceId") or ""))
        cam = self._cameras.get(device_id)
        if cam is None or cam.stopping_pipelines:
            return {"ok": False}
        request_fingerprint = hashlib.sha256(
            json.dumps(request, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        active = next(
            (
                operation
                for operation in self._analysis_profile_operations.values()
                if operation.get("deviceId") == device_id
                and operation.get("status") in {"queued", "running"}
            ),
            None,
        )
        if active is not None:
            if active.get("requestFingerprint") != request_fingerprint:
                return {"ok": False}
            return {
                "ok": True,
                "accepted": True,
                "operationId": active["operationId"],
                "status": active["status"],
            }
        operation_id = uuid.uuid4().hex
        now = datetime.now(UTC).isoformat()
        self._analysis_profile_operations[operation_id] = {
            "operationId": operation_id,
            "deviceId": device_id,
            "status": "queued",
            "createdAt": now,
            "updatedAt": now,
            "requestFingerprint": request_fingerprint,
        }
        # Bound the in-memory operation history without pruning active requests.
        if len(self._analysis_profile_operations) > 64:
            for old_id, old in tuple(self._analysis_profile_operations.items()):
                if old.get("status") in {"succeeded", "failed"}:
                    self._analysis_profile_operations.pop(old_id, None)
                    break
        task = asyncio.create_task(
            self._run_analysis_profile_operation(operation_id, request),
            name=f"keystone-analysis-operation-{device_id}",
        )
        self._analysis_profile_operation_tasks[operation_id] = task
        return {"ok": True, "accepted": True, "operationId": operation_id, "status": "queued"}

    async def _run_analysis_profile_operation(
        self, operation_id: str, request: dict[str, Any]
    ) -> None:
        operation = self._analysis_profile_operations[operation_id]
        operation.update(status="running", phase="validating", updatedAt=datetime.now(UTC).isoformat())
        device_id = normalize_camera_id(str(request.get("deviceId") or ""))
        cam = self._cameras.get(device_id)
        if cam is not None:
            cam.analysis_switch_failure = None
        try:
            self._set_analysis_profile_operation_phase(operation_id, "validating")
            async with asyncio.timeout(ANALYSIS_PROFILE_OPERATION_TIMEOUT_S):
                result = await self.update_analysis_profile(request, operation_id=operation_id)
        except TimeoutError:
            operation.update(
                status="failed",
                phase="failed",
                error="analysis_profile_transaction_deadline_exceeded",
            )
        except asyncio.CancelledError:
            operation.update(status="failed", error="operation_cancelled")
            raise
        except ValueError:
            device_id = normalize_camera_id(str(request.get("deviceId") or ""))
            cam = self._cameras.get(device_id)
            error = cam.analysis_switch_failure if cam is not None else None
            operation.update(
                status="failed",
                error=error or "analysis_profile_update_rejected",
            )
        except Exception as exc:
            LOG.error(
                "Analysis profile operation failed camSuffix=%s errorType=%s",
                str(request.get("deviceId", ""))[-4:], type(exc).__name__,
            )
            operation.update(status="failed", error="analysis_profile_operation_failed")
        else:
            operation.update(status="succeeded", phase="complete", result=result)
        finally:
            operation["updatedAt"] = datetime.now(UTC).isoformat()
            self._analysis_profile_operation_tasks.pop(operation_id, None)

    def get_analysis_profile_operation(self, operation_id: str) -> dict[str, Any] | None:
        operation = self._analysis_profile_operations.get(operation_id)
        return (
            {key: value for key, value in operation.items() if key != "requestFingerprint"}
            if operation is not None
            else None
        )

    def _set_analysis_profile_operation_phase(self, operation_id: str | None, phase: str) -> None:
        if operation_id is None:
            return
        operation = self._analysis_profile_operations.get(operation_id)
        if operation is not None and operation.get("status") == "running":
            operation.update(phase=phase, updatedAt=datetime.now(UTC).isoformat())

    async def update_analysis_profile(
        self, request: dict[str, Any], *, operation_id: str | None = None,
        restoring: bool = False,
        restore_expected: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        device_id = normalize_camera_id(str(request.get("deviceId") or ""))
        cam = self._cameras.get(device_id)
        if cam is None or cam.stopping_pipelines:
            raise ValueError("Camera is not paired")
        async with cam.analysis_update_lock:
            if self._cameras.get(device_id) is not cam or cam.stopping_pipelines:
                raise ValueError("Camera pairing changed before the analysis setting could be applied")
            if restoring and self._analysis_profiles.get(device_id, {}) != restore_expected:
                raise ValueError("Saved analysis settings changed during restoration")
            return await self._update_analysis_profile_locked(
                cam, request, operation_id=operation_id, restoring=restoring,
            )

    async def _update_analysis_profile_locked(
        self,
        cam: PairedCameraState,
        request: dict[str, Any],
        *,
        operation_id: str | None = None,
        restoring: bool = False,
    ) -> dict[str, Any]:
        """Validate, persist, then atomically change one camera's analysis reader."""
        device_id = cam.device_id
        generation = cam.profile_generation
        profile_token = request.get(
            "profileToken", cam.analysis_profile_token if cam.analysis_mode == "profile" else None
        )
        option: OnvifProfileStream | None = None
        if profile_token is not None:
            option = next(
                (item for item in cam.profile_catalog if item.profile.token == profile_token), None
            )
            if option is None and "profileToken" in request:
                raise ValueError("Profile must be rediscovered for the current pairing")
        if option is not None and "profileToken" in request:
            eligibility_reason = self._profile_eligibility_reason(cam, option)
            if eligibility_reason is not None:
                raise ValueError(f"Profile is not eligible for analysis: {eligibility_reason}")
            if not self._profile_source_matched(cam, option):
                raise ValueError("Profile source is not bound to the paired camera")
            if option.playback is None or option.playback.get("status") != "playable":
                raise ValueError("Profile has not passed playback verification")
            if option.view_compatible is not True:
                raise ValueError("Profile view cannot be mapped to the paired stream")

        detect_fps = (
            request.get("detectFps")
            if "detectFps" in request
            else cam.analysis_detect_fps
        )
        max_width = (
            request.get("maxWidth")
            if "maxWidth" in request
            else cam.analysis_max_width
        )
        snapshot_max_width = (
            request.get("snapshotMaxWidth")
            if "snapshotMaxWidth" in request
            else cam.analysis_snapshot_max_width
        )
        package_enabled = (
            request.get("packageEnabled")
            if "packageEnabled" in request
            else cam.package_detection_override
        )
        lpr_provider = (
            request.get("lprProvider")
            if "lprProvider" in request
            else cam.lpr_provider_override
        )
        friendly_name = (
            request.get("name") if "name" in request else cam.friendly_name_override
        )
        if snapshot_max_width is not None and (
            isinstance(snapshot_max_width, bool)
            or not isinstance(snapshot_max_width, int)
            or snapshot_max_width < 0
            or snapshot_max_width > 7680
            or (snapshot_max_width and snapshot_max_width < 320)
            or snapshot_max_width % 2
        ):
            raise ValueError("snapshotMaxWidth must be zero or an even integer from 320 to 7680")
        if package_enabled is not None and not isinstance(package_enabled, bool):
            raise ValueError("packageEnabled must be a boolean or null")
        if package_enabled is True and not self.package_advertised:
            raise ValueError("Package detection is not enabled for this Keystone instance")
        if lpr_provider is not None and lpr_provider not in {"native", "disabled"}:
            raise ValueError("lprProvider must be native or disabled")
        if lpr_provider == "native" and not self.lpr_advertised:
            raise ValueError("Native LPR is not enabled for this Keystone instance")
        if friendly_name is not None and (
            not isinstance(friendly_name, str)
            or not friendly_name.strip()
            or len(friendly_name.strip()) > 64
            or not friendly_name.isprintable()
        ):
            raise ValueError("name must be between 1 and 64 printable characters")
        if friendly_name is not None:
            friendly_name = friendly_name.strip()
        camera_settings = {
            "snapshotMaxWidth": snapshot_max_width,
            "packageEnabled": package_enabled,
            "lprProvider": lpr_provider,
            "name": friendly_name,
        }
        requested_profile_token = profile_token
        current_profile_token = (
            cam.analysis_profile_token if cam.analysis_mode == "profile" else None
        )
        current_source_token = cam.analysis_source_token if current_profile_token else None
        current_source_config_token = (
            cam.analysis_source_config_token if current_profile_token else None
        )
        target_source_token = (
            current_source_token if "profileToken" not in request
            else option.profile.source_token if option else None
        )
        target_source_config_token = (
            current_source_config_token if "profileToken" not in request
            else option.profile.source_config_token if option else None
        )
        effective_detect_fps = (
            float(detect_fps)
            if detect_fps is not None
            else float(self._analysis_defaults.get("detectFps") or self.config.aiport.detect_fps)
        )
        effective_max_width = (
            int(max_width)
            if max_width is not None
            else int(self._analysis_defaults.get("maxWidth") or self.config.aiport.analyze_max_width)
        )
        effective_snapshot_width = (
            snapshot_max_width
            if snapshot_max_width is not None
            else int(
                self.config.aiport.snapshot_max_width
                if self._analysis_defaults.get("snapshotMaxWidth") is None
                else self._analysis_defaults["snapshotMaxWidth"]
            )
        )
        same_camera_settings = (
            snapshot_max_width == cam.analysis_snapshot_max_width
            and package_enabled == cam.package_detection_override
            and lpr_provider == cam.lpr_provider_override
            and friendly_name == cam.friendly_name_override
        )
        metadata_only = not any(
            key in request for key in ("profileToken", "detectFps", "maxWidth", "snapshotMaxWidth")
        )
        route = self._resolve_media_route(cam)
        reader = cam.analysis_reader_process
        now = time.monotonic()
        same_paired_input = (
            not cam.analysis_blocked
            and cam.analysis_pending_generation is None
            and route.reuse_paired_reader
            and not route.wait_reason
            and (profile_token is None or (option is not None and option.matches_paired_stream))
            and reader is not None and reader.returncode is None
            and cam.analysis_reader_analysis_generation == cam.analysis_generation
            and cam.analysis_reader_input_id == self._media_input_id(cam.stream_url)
            and cam.latest_frame_at > 0 and now - cam.latest_frame_at < 10
            and cam.analysis_consumer_last_completed_mono > 0
            and now - cam.analysis_consumer_last_completed_mono < 10
        )
        analysis_unchanged = (
            (not cam.analysis_blocked or metadata_only)
            and (
                same_paired_input
                or (
                    cam.analysis_mode == ("profile" if profile_token else "follow_protect")
                    and current_profile_token == requested_profile_token
                    and current_source_token == target_source_token
                    and current_source_config_token == target_source_config_token
                )
            )
            and self._effective_analysis_fps(cam) == effective_detect_fps
            and self._effective_analysis_width(cam) == effective_max_width
            and self._effective_snapshot_width(cam) == effective_snapshot_width
        )
        if analysis_unchanged:
            async with cam.analysis_switch_lock:
                if (
                    self._cameras.get(device_id) is not cam
                    or cam.stopping_pipelines
                    or cam.profile_generation != generation
                    or ("profileToken" in request and cam.profile_discovery_status == "discovering")
                    or (
                        "profileToken" in request and option is not None
                        and not any(item is option for item in cam.profile_catalog)
                    )
                ):
                    raise ValueError("Camera pairing or ONVIF profile catalog changed before settings were saved")
                await self._save_analysis_profile_setting(
                    device_id,
                    profile_token=requested_profile_token,
                    source_token=target_source_token,
                    source_config_token=target_source_config_token,
                    detect_fps=float(detect_fps) if detect_fps is not None else None,
                    max_width=max_width,
                    camera_settings=camera_settings,
                    profile_media=(
                        cam.analysis_reader_input_observed if same_paired_input and option else None
                    ),
                    profile_view=self._profile_view_settings(option) if same_paired_input and option else None,
                )
                if same_paired_input:
                    cam.analysis_mode = "profile" if requested_profile_token else "follow_protect"
                    cam.analysis_profile_token = requested_profile_token
                    cam.analysis_source_token = target_source_token
                    cam.analysis_source_config_token = target_source_config_token
                cam.analysis_detect_fps = float(detect_fps) if detect_fps is not None else None
                cam.analysis_max_width = max_width
                cam.analysis_snapshot_max_width = snapshot_max_width
                cam.package_detection_override = package_enabled
                cam.lpr_provider_override = lpr_provider
                cam.friendly_name_override = friendly_name
                self._refresh_tracker_types(cam)
            return {
                "ok": True,
                "mode": cam.analysis_mode,
                "profileToken": cam.analysis_profile_token,
                "status": cam.analysis_status,
                "unchanged": same_camera_settings and current_profile_token == requested_profile_token,
                "readerRestarted": False,
            }
        if profile_token and (
            option is None
            or option.profile.source_token != target_source_token
            or option.profile.source_config_token != target_source_config_token
        ):
            raise ValueError("The fixed Profile must be revalidated before restarting analysis")
        candidate: FlvStreamRelay | None = None
        candidate_is_paired = option is None or option.matches_paired_stream
        async with cam.analysis_switch_lock:
            starting_analysis_generation = cam.analysis_generation
            cam.analysis_switch_failure = None
        previous_state = {
            "mode": cam.analysis_mode,
            "profile_token": cam.analysis_profile_token,
            "source_token": cam.analysis_source_token,
            "source_config_token": cam.analysis_source_config_token,
            "detect_fps": cam.analysis_detect_fps,
            "max_width": cam.analysis_max_width,
            "snapshot_max_width": cam.analysis_snapshot_max_width,
            "package_enabled": cam.package_detection_override,
            "lpr_provider": cam.lpr_provider_override,
            "friendly_name": cam.friendly_name_override,
            "blocked": cam.analysis_blocked,
            "relay": cam.analysis_relay,
        }
        previous_saved_entry = dict(self._analysis_profiles.get(device_id, {}))
        candidate_observed: dict[str, Any] | None = None
        if option is not None and not candidate_is_paired:
            self._set_analysis_profile_operation_phase(operation_id, "validating_media")
            try:
                validate_profile_rtsp_url(option.rtsp_url)
                verify_profile_media_tools(
                    self.config.ffmpeg_path,
                    ffprobe_path=resolve_ffprobe(self.config.ffmpeg_path),
                )
            except ProfileMediaSecurityError:
                cam.analysis_switch_failure = "analysis_media_security_verification_failed"
                raise ValueError(
                    "Independent profile media tools or source failed security verification"
                ) from None
            ffprobe = resolve_ffprobe(self.config.ffmpeg_path)
            if ffprobe is None:
                raise ValueError("FFprobe is unavailable; candidate reader was not activated")
            try:
                async with cam.analysis_switch_lock:
                    if cam.analysis_generation != starting_analysis_generation:
                        raise ValueError("Analysis profile change was superseded")
                playback = await verify_rtsp_profile_transport(
                    ffprobe,
                    self.config.ffmpeg_path,
                    option.rtsp_url,
                    transport="tcp",
                    timeout=float(self._profile_refresh_settings()["profileVerificationTimeoutSeconds"]),
                )
                observed = playback.get("observed")
                if playback.get("status") != "playable" or not playback.get("decodedFrames"):
                    cam.analysis_switch_failure = "candidate_rtsp_verification_failed"
                    raise ValueError("Candidate Profile did not produce a verified decoded video frame")
                if (
                    not observed
                    or observed.get("width") != option.profile.width
                    or observed.get("height") != option.profile.height
                ):
                    cam.analysis_switch_failure = "candidate_resolution_mismatch"
                    raise ValueError("Candidate input resolution differs from its declared Profile")
                observed_codec = str((observed or {}).get("codec") or "").casefold().replace(".", "")
                if observed_codec not in {"h264", "avc", "avc1", "hevc", "h265"}:
                    cam.analysis_switch_failure = "candidate_codec_not_observed"
                    raise ValueError("Candidate Profile video codec could not be verified")
                # Independent profiles always use the already verified hardened RTSP
                # locator. Protect's paired FLV relay remains reserved for Follow Protect.
                candidate_observed = observed
                if restoring:
                    saved = self._analysis_profiles.get(device_id, {})
                    saved_media = saved.get("profileMedia") or {}
                    current_media = self._clean_profile_media(candidate_observed)
                    if (
                        any(current_media.get(key) != value for key, value in saved_media.items())
                        or (
                            saved.get("profileView")
                            and saved["profileView"] != self._profile_view_settings(option)
                        )
                    ):
                        cam.analysis_switch_failure = "saved_profile_media_changed"
                        raise ValueError("Saved Profile media changed and requires review")
                paired_observed = cam.profile_observed_paired
                paired_reference = next(
                    (item for item in cam.profile_catalog if item.matches_paired_stream),
                    None,
                )
                if paired_reference is None:
                    raise ValueError(
                        "The paired Profile could not be verified for view compatibility"
                    )
                # The paired RTSP reader may not expose FFmpeg metadata yet. The ONVIF paired
                # profile still supplies declared dimensions while the matching SourceToken
                # and SourceConfigurationToken prove that both profiles use the same source
                # crop/orientation. The candidate itself must have real decoded-frame metadata.
                compatible, compatibility_reason = profile_view_compatibility_result(
                    option.profile,
                    paired_reference.profile,
                    candidate_observed,
                    paired_observed,
                )
                if compatible is not True:
                    cam.analysis_switch_failure = "candidate_view_incompatible"
                    raise ValueError(
                        "Candidate reader view compatibility was not verified: "
                        f"{compatibility_reason}"
                    )
                self._set_analysis_profile_operation_phase(operation_id, "activating_reader")
            except asyncio.CancelledError:
                if cam.analysis_candidate_relay is candidate:
                    cam.analysis_candidate_relay = None
                if candidate is not None:
                    await candidate.stop()
                raise
            except Exception as exc:
                if cam.analysis_candidate_relay is candidate:
                    cam.analysis_candidate_relay = None
                if candidate is not None:
                    await candidate.stop()
                cam.analysis_fallback_count += 1
                if cam.analysis_switch_failure is None:
                    cam.analysis_switch_failure = "candidate_reader_validation_failed"
                if isinstance(exc, ValueError):
                    raise
                raise ValueError("Candidate reader validation failed") from None

        old_relay: FlvStreamRelay | None = None
        committed = False
        reader_generation_before_activation: int | None = None
        try:
            async with cam.analysis_switch_lock:
                if cam.analysis_generation != starting_analysis_generation:
                    cam.analysis_fallback_count += 1
                    cam.analysis_switch_failure = "analysis_switch_superseded"
                    raise ValueError("Analysis profile change was superseded")
                if (
                    self._cameras.get(device_id) is not cam
                    or cam.profile_generation != generation
                    or cam.stopping_pipelines
                    or cam.profile_discovery_status == "discovering"
                    or (
                        option is not None
                        and not any(item is option for item in cam.profile_catalog)
                    )
                ):
                    raise ValueError("Camera pairing or ONVIF profile catalog changed during validation")
                cam.analysis_generation += 1
                switch_generation = cam.analysis_generation
                cam.analysis_pending_generation = switch_generation
                old_relay = cam.analysis_relay
                cam.analysis_candidate_relay = None
                cam.analysis_fallback_relay = (
                    old_relay if old_relay is not None and old_relay is not candidate else None
                )
                if old_relay is not None:
                    cam.analysis_relay_restarts += old_relay.restarts
                cam.analysis_mode = "profile" if option else "follow_protect"
                cam.analysis_profile_token = option.profile.token if option else None
                cam.analysis_source_token = option.profile.source_token if option else None
                cam.analysis_source_config_token = option.profile.source_config_token if option else None
                cam.analysis_relay = candidate
                cam.analysis_detect_fps = float(detect_fps) if detect_fps is not None else None
                cam.analysis_max_width = max_width
                cam.analysis_snapshot_max_width = snapshot_max_width
                cam.package_detection_override = package_enabled
                cam.lpr_provider_override = lpr_provider
                cam.friendly_name_override = friendly_name
                cam.analysis_blocked = False
                cam.analysis_failure = None
                cam.analysis_switch_failure = None
                cam.analysis_status = "starting" if option else "active"
                cam.analysis_ready_event.clear()
                committed = True
                cam.latest_frame = b""
                cam.latest_frame_at = 0.0
                cam.analysis_frame_times.clear()
                cam.analysis_output_resolution = None
                cam.analysis_output_measured_at = None
                reader_generation_before_activation = cam.analysis_reader_generation
                activation_timeout = min(
                    ANALYSIS_SWITCH_READY_TIMEOUT_S,
                    float(self._profile_refresh_settings()["analysisActivationTimeoutSeconds"]),
                )
                activation_deadline = time.monotonic() + activation_timeout
                consumer_ready_before = cam.analysis_consumer_last_completed_mono
                await self._restart_analyzer_after_profile_change(cam)
        except BaseException as exc:
            restored = False
            rollback_error: Exception | None = None
            if committed:
                rollback_task = asyncio.create_task(
                    self._rollback_analysis_profile_activation(
                        cam,
                        previous_state,
                        generation=generation,
                        switch_generation=switch_generation,
                    )
                )
                try:
                    restored = await asyncio.shield(rollback_task)
                except asyncio.CancelledError:
                    outcome, = await asyncio.gather(rollback_task, return_exceptions=True)
                    if isinstance(outcome, Exception):
                        rollback_error = outcome
                    else:
                        restored = outcome is True
                except Exception as rollback_exc:
                    rollback_error = rollback_exc
                if restored and candidate is not None and candidate is not old_relay:
                    stop_task = asyncio.create_task(candidate.stop())
                    try:
                        await asyncio.shield(stop_task)
                    except asyncio.CancelledError:
                        await asyncio.gather(stop_task, return_exceptions=True)
                    except Exception as stop_exc:
                        LOG.warning(
                            "Analysis candidate cleanup failed camSuffix=%s errorType=%s",
                            cam.device_id[-4:],
                            type(stop_exc).__name__,
                        )
            else:
                if cam.analysis_candidate_relay is candidate:
                    cam.analysis_candidate_relay = None
                if candidate is not None and candidate is not cam.analysis_relay:
                    await candidate.stop()
            if committed and not isinstance(exc, asyncio.CancelledError):
                rollback_status = "restored" if restored else "unconfirmed"
                LOG.error(
                    "Analysis profile activation failed camSuffix=%s errorType=%s rollback=%s rollbackErrorType=%s",
                    cam.device_id[-4:],
                    type(exc).__name__,
                    rollback_status,
                    type(rollback_error).__name__ if rollback_error else None,
                )
                if restored:
                    raise ValueError(
                        "Candidate Analyzer activation failed; previous analysis source was restored"
                    ) from None
                raise ValueError(
                    "Candidate Analyzer activation failed; rollback could not be confirmed"
                ) from None
            raise
        try:
            self._set_analysis_profile_operation_phase(operation_id, "waiting_for_reader_frame")
            await asyncio.wait_for(
                cam.analysis_ready_event.wait(),
                timeout=max(0.01, activation_deadline - time.monotonic()),
            )
            self._set_analysis_profile_operation_phase(operation_id, "waiting_for_consumer")
            consumer_ready_after = max(consumer_ready_before, cam.analysis_reader_started_mono)
            while cam.analysis_consumer_last_completed_mono <= consumer_ready_after:
                remaining = activation_deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError
                await asyncio.sleep(min(0.05, remaining))
            self._set_analysis_profile_operation_phase(operation_id, "committing")
            async with cam.analysis_switch_lock:
                if (
                    self._cameras.get(device_id) is not cam
                    or cam.profile_generation != generation
                    or cam.analysis_generation != switch_generation
                    or cam.stopping_pipelines
                ):
                    raise ValueError("Camera pairing changed during activation")
                route = self._resolve_media_route(cam)
                reader = cam.analysis_reader_process
                if (
                    route.wait_reason
                    or reader is None or reader.returncode is not None
                    or cam.analysis_reader_analysis_generation != switch_generation
                    or cam.analysis_reader_input_id != self._media_input_id(route.analysis_url)
                ):
                    raise ValueError("Candidate Reader input did not match the requested route")
                if option is not None:
                    actual = (
                        getattr(self._local_analysis_flv_relay(cam), "input_observed", None)
                        if cam.analysis_reader_input_mode == "shared_flv"
                        else cam.analysis_reader_input_observed
                    )
                    expected = candidate_observed or option.observed
                    if not actual or not expected or any(
                        actual.get(key) != expected.get(key) for key in ("codec", "width", "height")
                    ):
                        raise ValueError("Candidate Reader input did not match the verified media")
                # The old durable setting remains authoritative until a real Reader
                # and a same-generation Consumer have both completed.
                await self._save_analysis_profile_setting(
                    device_id,
                    profile_token=profile_token,
                    source_token=target_source_token,
                    source_config_token=target_source_config_token,
                    detect_fps=float(detect_fps) if detect_fps is not None else None,
                    max_width=max_width,
                    camera_settings=camera_settings,
                    profile_media=(
                        candidate_observed or cam.analysis_reader_input_observed or option.observed
                    ) if option else None,
                    profile_view=self._profile_view_settings(option) if option else None,
                )
                try:
                    if (
                        self._cameras.get(device_id) is not cam
                        or cam.profile_generation != generation
                        or cam.analysis_generation != switch_generation
                        or cam.stopping_pipelines
                    ):
                        raise ValueError("Camera pairing changed during activation")
                    if cam.tracker is not None:
                        cam.tracker.reset_geometry(keep_event_history=True)
                    self._refresh_tracker_types(cam)
                    cam.analysis_pending_generation = None
                    cam.analysis_last_switch = datetime.now(UTC).isoformat()
                except BaseException:
                    await self._restore_analysis_profile_entry(device_id, previous_saved_entry)
                    raise
        except asyncio.CancelledError:
            rollback_task = asyncio.create_task(
                self._rollback_analysis_profile_activation(
                    cam,
                    previous_state,
                    generation=generation,
                    switch_generation=switch_generation,
                )
            )
            try:
                restored = await asyncio.shield(rollback_task)
            except asyncio.CancelledError:
                outcome, = await asyncio.gather(rollback_task, return_exceptions=True)
                restored = outcome is True
            if restored and candidate is not None and candidate is not old_relay:
                stop_task = asyncio.create_task(candidate.stop())
                try:
                    await asyncio.shield(stop_task)
                except asyncio.CancelledError:
                    await asyncio.gather(stop_task, return_exceptions=True)
            raise
        except TimeoutError:
            reader = cam.analysis_reader_process
            reader_started = (
                reader_generation_before_activation is not None
                and cam.analysis_reader_analysis_generation == switch_generation
                and cam.analysis_reader_generation > reader_generation_before_activation
            )
            if cam.analysis_ready_event.is_set() and reader_started:
                failure_reason = "analysis_consumer_completion_timeout"
            elif reader is not None and reader.returncode is not None:
                failure_reason = "analysis_reader_exited_before_first_frame"
            elif reader is None and reader_started:
                failure_reason = "analysis_reader_exited_before_first_frame"
            elif reader is None:
                failure_reason = "analysis_reader_start_failed"
            else:
                failure_reason = "analysis_reader_first_frame_timeout"
            try:
                self._set_analysis_profile_operation_phase(operation_id, "rolling_back")
                restored = await self._rollback_analysis_profile_activation(
                    cam,
                    previous_state,
                    generation=generation,
                    switch_generation=switch_generation,
                    failure_reason=failure_reason,
                )
            except OSError:
                cam.analysis_failure = "analysis_profile_rollback_persistence_failed"
                cam.analysis_switch_failure = "analysis_profile_rollback_persistence_failed"
                raise ValueError("Candidate reader failed and the previous selection could not be persisted") from None
            except Exception as exc:
                cam.analysis_failure = "analysis_profile_rollback_failed"
                cam.analysis_switch_failure = "analysis_profile_rollback_failed"
                LOG.error(
                    "Analysis profile timeout rollback failed camSuffix=%s errorType=%s",
                    cam.device_id[-4:],
                    type(exc).__name__,
                )
                raise ValueError(
                    "Candidate reader failed and the previous analysis source could not be restored"
                ) from None
            if restored:
                if candidate is not None and candidate is not old_relay:
                    await candidate.stop()
                raise ValueError(
                    "Candidate reader produced no decoded frame before the startup deadline; "
                    "the previous analysis source was restored"
                ) from None
            raise ValueError(
                "Camera pairing changed before the analysis reader could become active"
            ) from None
        except (ValueError, OSError) as exc:
            restored = await self._rollback_analysis_profile_activation(
                cam, previous_state, generation=generation, switch_generation=switch_generation,
                failure_reason="analysis_profile_commit_failed",
            )
            raise ValueError(
                "Candidate could not be committed; previous analysis restored"
                if restored else "Candidate could not be committed; rollback unconfirmed"
            ) from exc
        if (
            self._cameras.get(device_id) is not cam
            or cam.profile_generation != generation
            or cam.stopping_pipelines
        ):
            raise ValueError("Camera pairing changed before the analysis reader became active")
        async with cam.analysis_switch_lock:
            if cam.analysis_generation != switch_generation:
                raise ValueError("Analysis profile change was superseded")
            cam.analysis_candidate_relay = None
            cam.analysis_fallback_relay = None
            cam.analysis_switch_failure = None
        if old_relay is not None and old_relay is not candidate:
            stop_task = asyncio.create_task(old_relay.stop())
            try:
                await asyncio.shield(stop_task)
            except asyncio.CancelledError:
                await asyncio.gather(stop_task, return_exceptions=True)
                raise
        return {
            "ok": True,
            "mode": cam.analysis_mode,
            "profileToken": cam.analysis_profile_token,
            "status": cam.analysis_status,
            "active": self._analysis_profile_is_active(cam, cam.analysis_profile_token, time.monotonic())
            if cam.analysis_mode == "profile"
            else cam.analysis_status == "active",
            "readerRestarted": True,
        }

    async def _rollback_analysis_profile_activation(
        self,
        cam: PairedCameraState,
        previous: dict[str, Any],
        *,
        generation: int,
        switch_generation: int,
        failure_reason: str = "candidate_activation_failed",
    ) -> bool:
        async with cam.analysis_switch_lock:
            if (
                self._cameras.get(cam.device_id) is not cam
                or cam.profile_generation != generation
                or cam.analysis_generation != switch_generation
                or cam.stopping_pipelines
            ):
                return False
            await self._save_analysis_profile_setting(
                cam.device_id,
                profile_token=previous["profile_token"],
                source_token=previous["source_token"],
                source_config_token=previous["source_config_token"],
                detect_fps=previous["detect_fps"],
                max_width=previous["max_width"],
                camera_settings={
                    "snapshotMaxWidth": previous["snapshot_max_width"],
                    "packageEnabled": previous["package_enabled"],
                    "lprProvider": previous["lpr_provider"],
                    "name": previous["friendly_name"],
                },
            )
            cam.analysis_mode = previous["mode"]
            cam.analysis_generation += 1
            cam.analysis_pending_generation = None
            cam.analysis_profile_token = previous["profile_token"]
            cam.analysis_source_token = previous["source_token"]
            cam.analysis_source_config_token = previous["source_config_token"]
            cam.analysis_detect_fps = previous["detect_fps"]
            cam.analysis_max_width = previous["max_width"]
            cam.analysis_snapshot_max_width = previous["snapshot_max_width"]
            cam.package_detection_override = previous["package_enabled"]
            cam.lpr_provider_override = previous["lpr_provider"]
            cam.friendly_name_override = previous["friendly_name"]
            self._refresh_tracker_types(cam)
            cam.analysis_blocked = previous["blocked"]
            cam.analysis_relay = previous["relay"]
            cam.analysis_candidate_relay = None
            cam.analysis_fallback_relay = None
            cam.analysis_status = "revalidating" if cam.analysis_blocked else "reconnecting"
            cam.analysis_failure = failure_reason
            cam.analysis_switch_failure = failure_reason
            cam.analysis_ready_event.clear()
            cam.latest_frame = b""
            cam.latest_frame_at = 0.0
            cam.analysis_frame_times.clear()
            cam.analysis_output_resolution = None
            cam.analysis_output_measured_at = None
            cam.analysis_fallback_count += 1
            await self._restart_analyzer_after_profile_change(cam)
            return True

    async def _restart_analyzer_after_profile_change(self, cam: PairedCameraState) -> None:
        """Finish the previous generation's cleanup before starting its replacement."""
        current = cam.analyzer_task
        if current is not None and current is not asyncio.current_task():
            if not current.done():
                current.cancel()
            try:
                await join_cancelled_task(current)
            except Exception as exc:
                # The old task's finally block has completed, so its failure must not prevent
                # restoring analysis. Do not include exception text: it may contain media data.
                LOG.warning(
                    "Previous analyzer task ended during profile change camSuffix=%s errorType=%s",
                    cam.device_id[-4:],
                    type(exc).__name__,
                )
            if cam.analyzer_task is current:
                cam.analyzer_task = None
        # A retiring Analyzer can emit its last JPEG while cancellation is unwinding. Clear its
        # signal only after teardown so it cannot satisfy the new generation's first-frame wait.
        cam.analysis_ready_event.clear()
        self._ensure_analyzer(cam)

    def _uses_camera_clock(self, cam: PairedCameraState) -> bool:
        target = str(self.config.aiport.camera_clock or "").strip().upper()
        return target in {"ALL", cam.device_id}

    def _create_camera_relay(self, cam: PairedCameraState) -> FlvStreamRelay:
        def local_consumers_wanted() -> bool:
            # Keep the upstream alive across a decoder restart, even without Protect channels.
            return any(task is not None and not task.done() for task in (cam.analyzer_task, cam.audio_vad_task))

        relay = FlvStreamRelay(
            ffmpeg_path=self.config.ffmpeg_path,
            device_id=cam.device_id,
            rtsp_url=self._resolve_media_route(cam).recording_url,
            include_audio=cam.audio,
            audio_header_timeout=self.config.aiport.flv_audio_header_timeout,
            client_ssl_context=self._client_ssl,
            expected_fingerprint=self.expected_fingerprint,
            clock_offset_ms=lambda: self._clock_offset_ms,
            camera_clock=self._uses_camera_clock(cam),
            local_consumers_wanted=local_consumers_wanted,
            vaapi_transcode=self._relay_vaapi_transcode(),
        )
        for channel, (destination, stream_name) in cam.channels.items():
            if channel not in _SUBSTREAM_CHANNELS or not (cam.substream_ready and cam.substream_url):
                relay.set_channel(channel, destination, stream_name)
        return relay

    @staticmethod
    def _clear_substream_state(cam: PairedCameraState) -> None:
        cam.substream_url = ""
        cam.substream_ready = False
        cam.substream_width = 0
        cam.substream_height = 0
        cam.substream_fps = 0

    def _create_substream_relay(self, cam: PairedCameraState, rtsp_url: str) -> FlvStreamRelay:
        relay_box: list[FlvStreamRelay] = []

        def on_unavailable() -> None:
            if relay_box:
                self._schedule_substream_fallback(cam, relay_box[0])

        relay = FlvStreamRelay(
            ffmpeg_path=self.config.ffmpeg_path,
            device_id=cam.device_id,
            rtsp_url=rtsp_url,
            include_audio=cam.audio,
            audio_header_timeout=self.config.aiport.flv_audio_header_timeout,
            client_ssl_context=self._client_ssl,
            expected_fingerprint=self.expected_fingerprint,
            clock_offset_ms=lambda: self._clock_offset_ms,
            camera_clock=False,
            max_consecutive_failures=3,
            on_unavailable=on_unavailable,
        )
        relay_box.append(relay)
        return relay

    async def _stop_substream_relay(self, cam: PairedCameraState) -> None:
        relay = cam.substream_relay
        if relay is not None:
            cam.substream_relay = None
            cam.substream_bytes_sent += relay.bytes_sent
            await relay.stop()

    async def _ensure_substream_relay(self, cam: PairedCameraState) -> FlvStreamRelay:
        if cam.substream_relay is not None and cam.substream_relay.rtsp_url != cam.substream_url:
            await self._stop_substream_relay(cam)
        if cam.substream_relay is None:
            cam.substream_relay = self._create_substream_relay(cam, cam.substream_url)
        return cam.substream_relay

    def _schedule_substream_fallback(
        self, cam: PairedCameraState, failed_relay: FlvStreamRelay
    ) -> None:
        if cam.stopping_pipelines:
            return
        if cam.substream_fallback_task is not None and not cam.substream_fallback_task.done():
            return
        cam.substream_fallback_task = asyncio.create_task(
            self._fallback_substream_to_main(cam, failed_relay),
            name=f"keystone-substream-fallback-{cam.device_id}",
        )

    async def _fallback_substream_to_main(
        self, cam: PairedCameraState, failed_relay: FlvStreamRelay
    ) -> None:
        async with self._cameras_lock:
            if (
                self._cameras.get(cam.device_id) is not cam
                or cam.stopping_pipelines
                or cam.substream_relay is not failed_relay
            ):
                return
            LOG.warning(
                "AI Port substream relay failed for %s; falling back to main relay for video2/video3",
                cam.device_id,
            )
            await self._stop_substream_relay(cam)
            self._clear_substream_state(cam)
            sub_channels = {
                ch: target for ch, target in cam.channels.items() if ch in _SUBSTREAM_CHANNELS
            }
            if sub_channels:
                if cam.relay is None or cam.relay.rtsp_url != cam.stream_url:
                    if cam.relay is not None:
                        await cam.relay.stop()
                    cam.relay = self._create_camera_relay(cam)
                for ch_key, (dest, stream_name) in sub_channels.items():
                    cam.relay.set_channel(ch_key, dest, stream_name)
                cam.relay.start()

    async def _discover_and_attach_substream(
        self, cam: PairedCameraState, stream_url: str
    ) -> None:
        try:
            sub = await discover_onvif_substream(stream_url, main_width=cam.width)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            LOG.debug("ONVIF substream discovery failed for %s: %s", cam.device_id, exc)
            return

        if sub is None:
            return

        # Probe the substream relay for a valid H.264 sequence header + keyframe before
        # moving video2/video3 off cam.relay so single-session or non-H.264 substreams
        # never black out live view.
        async with self._cameras_lock:
            if (
                self._cameras.get(cam.device_id) is not cam
                or cam.stopping_pipelines
                or cam.stream_url != stream_url
            ):
                return
            await self._stop_substream_relay(cam)
            probe_relay = self._create_substream_relay(cam, sub.url)
            cam.substream_relay = probe_relay
            probe_timeout = (
                max(15.0, self.config.aiport.flv_audio_header_timeout + 5.0)
                if cam.audio
                else 15.0
            )

        with probe_relay.hold_probe():
            try:
                ready = await probe_relay.wait_until_ready(
                    timeout=probe_timeout, max_failures=2
                )
                async with self._cameras_lock:
                    if (
                        self._cameras.get(cam.device_id) is not cam
                        or cam.stopping_pipelines
                        or cam.stream_url != stream_url
                        or cam.substream_relay is not probe_relay
                    ):
                        if cam.substream_relay is probe_relay:
                            await self._stop_substream_relay(cam)
                        else:
                            await probe_relay.stop()
                        return

                    if not ready or probe_relay.avc_incompatible or probe_relay.unavailable:
                        LOG.warning(
                            "AI Port ONVIF substream for %s (%dx%d, profile=%s) failed readiness probe (%s); "
                            "keeping video2/video3 on main relay",
                            cam.device_id,
                            sub.width,
                            sub.height,
                            sub.profile_token,
                            probe_relay.last_error or "timeout",
                        )
                        await self._stop_substream_relay(cam)
                        self._clear_substream_state(cam)
                        return

                    cam.substream_url = sub.url
                    cam.substream_ready = True
                    cam.substream_width = sub.width
                    cam.substream_height = sub.height
                    cam.substream_fps = sub.fps
                    LOG.info(
                        "AI Port discovered ONVIF substream for %s (%dx%d@%dfps, profile=%s)",
                        cam.device_id,
                        sub.width,
                        sub.height,
                        sub.fps,
                        sub.profile_token,
                    )

                    sub_channels = {
                        ch: target for ch, target in cam.channels.items() if ch in _SUBSTREAM_CHANNELS
                    }
                    if sub_channels:
                        for ch_key, (dest, stream_name) in sub_channels.items():
                            if cam.relay is not None:
                                cam.relay.remove_channel(ch_key)
                            probe_relay.set_channel(ch_key, dest, stream_name)
                        probe_relay.start()
                    else:
                        await self._stop_substream_relay(cam)
            except asyncio.CancelledError:
                await probe_relay.stop()
                raise

    def _relay_vaapi_transcode(self) -> VaapiTranscode | None:
        accel = self.config.acceleration
        hardware_decode = accel.ffmpeg_hwaccel in {"auto", "vaapi"}
        if not accel.enabled or accel.ffmpeg_transcode == "none":
            return None
        if accel.ffmpeg_transcode == "auto" and not hardware_decode:
            return None
        if not probe_vaapi_device(accel.ffmpeg_device):
            return None
        return VaapiTranscode(
            device=accel.ffmpeg_device,
            hardware_decode=hardware_decode,
            cqp=accel.ffmpeg_transcode_qp if accel.ffmpeg_transcode_rc_mode == "cqp" else None,
        )

    @staticmethod
    def _local_flv_relay(cam: PairedCameraState) -> FlvStreamRelay | None:
        relay = cam.relay
        if isinstance(relay, FlvStreamRelay) and not relay.avc_incompatible:
            return relay
        return None

    @classmethod
    def _local_analysis_flv_relay(cls, cam: PairedCameraState) -> FlvStreamRelay | None:
        route = cls._resolve_media_route(cam)
        return cls._local_flv_relay(cam) if route.reuse_paired_reader else None

    @staticmethod
    def _resolve_media_route(cam: PairedCameraState) -> MediaRoute:
        preview = cam.substream_url if cam.substream_ready and cam.substream_url else cam.stream_url
        if cam.analysis_mode != "profile":
            return MediaRoute(cam.stream_url, preview, cam.stream_url, True, None)
        token = cam.analysis_profile_token
        option = next((item for item in cam.profile_catalog if item.profile.token == token), None)
        paired = [item for item in cam.profile_catalog if item.matches_paired_stream]
        reason = None
        if option is None:
            reason = "fixed_profile_not_found"
        elif (
            len(paired) != 1
            or not cam.analysis_source_token
            or option.profile.source_token != cam.analysis_source_token
            or option.profile.source_config_token != cam.analysis_source_config_token
            or paired[0].profile.source_token != cam.analysis_source_token
        ):
            reason = "fixed_profile_source_mismatch"
        elif option.view_compatible is not True:
            reason = "fixed_profile_view_unverified"
        if reason or option is None:
            return MediaRoute(cam.stream_url, preview, "", False, token, reason)
        shared = option.matches_paired_stream
        return MediaRoute(
            cam.stream_url, preview, cam.stream_url if shared else option.rtsp_url, shared, token
        )

    @classmethod
    def _analysis_stream_url(cls, cam: PairedCameraState) -> str:
        return cls._resolve_media_route(cam).analysis_url

    def _media_input_id(self, url: str) -> str | None:
        """Correlate targets within this process without exposing credentials or locators."""
        if not url:
            return None
        try:
            parsed = urlsplit(url)
            scheme = parsed.scheme.lower()
            port = parsed.port or {"rtsp": 554, "rtsps": 322}.get(scheme)
            target = (scheme, parsed.hostname, port, parsed.path, parsed.query)
        except ValueError:
            return None
        encoded = json.dumps(target, separators=(",", ":")).encode()
        return hmac.new(self._media_identity_key, encoded, hashlib.sha256).hexdigest()[:24]

    @staticmethod
    def _duration_percentile(
        samples: deque[tuple[float, float]], now: float, fraction: float
    ) -> float | None:
        values = sorted(duration for sampled_at, duration in samples if now - sampled_at <= 300.0)
        if not values:
            return None
        index = min(len(values) - 1, max(0, math.ceil(fraction * len(values)) - 1))
        return round(values[index], 2)

    def _analysis_profile_is_active(
        self, cam: PairedCameraState, profile_token: str, now: float
    ) -> bool:
        process = cam.analysis_reader_process
        if (
            cam.analysis_mode != "profile"
            or cam.analysis_blocked
            or cam.analysis_pending_generation is not None
            or cam.analysis_profile_token != profile_token
            or process is None
            or process.returncode is not None
            or cam.analyzer_task is None
            or cam.analyzer_task.done()
            or cam.latest_frame_at <= 0
        ):
            return False
        target_fps = self._effective_analysis_fps(cam)
        stale_after = max(10.0, min(45.0, 3.0 / max(target_fps, 0.1)))
        return now - cam.latest_frame_at <= stale_after

    def _analysis_stream_status(self, cam: PairedCameraState, now: float) -> dict[str, Any]:
        switching = cam.analysis_pending_generation is not None
        configured_token = (
            self._analysis_profiles.get(cam.device_id, {}).get("profileToken")
            if switching else cam.analysis_profile_token
        )
        selected = next(
            (
                item for item in cam.profile_catalog
                if cam.analysis_mode == "profile" and item.profile.token == cam.analysis_profile_token
            ),
            None,
        )
        relay = None if cam.analysis_blocked else self._local_analysis_flv_relay(cam)
        process = cam.analysis_reader_process
        process_alive = process is not None and process.returncode is None
        task_running = cam.analyzer_task is not None and not cam.analyzer_task.done()
        frame_age = max(0.0, now - cam.latest_frame_at) if cam.latest_frame_at > 0 else None
        frame_times = cam.analysis_frame_times
        while frame_times and now - frame_times[0] > 60:
            frame_times.popleft()
        observed_fps = _sampled_fps(frame_times)
        reader_frame_times = cam.analysis_reader_current_frame_times
        while reader_frame_times and now - reader_frame_times[0] > 60:
            reader_frame_times.popleft()
        reader_fps = _sampled_fps(reader_frame_times)
        consumer_frame_times = cam.analysis_consumer_frame_times
        while consumer_frame_times and now - consumer_frame_times[0] > 60:
            consumer_frame_times.popleft()
        consumer_fps = _sampled_fps(consumer_frame_times)
        target_fps = self._effective_analysis_fps(cam)
        # FFmpeg's input FPS is nominal metadata. Only use it to account for
        # a source-limited cap while the reader actually keeps up with it.
        input_metadata = None
        if process_alive and cam.analysis_reader_analysis_generation == cam.analysis_generation:
            if cam.analysis_reader_input_mode == "shared_flv" and relay:
                input_metadata = getattr(relay, "input_observed", None)
            else:
                input_metadata = cam.analysis_reader_input_observed
        nominal_fps = (input_metadata or {}).get("fps")
        if not isinstance(nominal_fps, (int, float)) or not 0 < nominal_fps <= 240:
            nominal_fps = None
        source_limited = bool(
            nominal_fps is not None and nominal_fps < target_fps
            and reader_fps is not None and reader_fps >= nominal_fps * 0.75
        )
        health_target_fps = nominal_fps if source_limited else target_fps
        frame_stale_after = max(10.0, min(45.0, 3.0 / max(target_fps, 0.1)))
        reader_fresh = frame_age is not None and frame_age <= frame_stale_after
        consumer_age = (
            max(0.0, now - cam.analysis_consumer_last_completed_mono)
            if cam.analysis_consumer_last_completed_mono > 0
            else None
        )
        consumer_fresh = consumer_age is not None and consumer_age <= frame_stale_after
        sample_span = frame_times[-1] - frame_times[0] if len(frame_times) > 1 else 0.0
        consumer_sample_span = (
            consumer_frame_times[-1] - consumer_frame_times[0]
            if len(consumer_frame_times) > 1 else 0.0
        )
        sustained_low_consumer_fps = bool(
            consumer_fps is not None
            and consumer_sample_span >= max(10.0, 3.0 / max(health_target_fps, 0.1))
            and consumer_fps < health_target_fps * 0.75
        )
        reader_output_frame_age = (
            max(0.0, now - cam.analysis_reader_current_output_frame_mono)
            if cam.analysis_reader_current_output_frame_mono > 0
            else None
        )
        reader_stdout_chunk_age = (
            max(0.0, now - cam.analysis_reader_last_stdout_chunk_mono)
            if cam.analysis_reader_last_stdout_chunk_mono > 0
            else None
        )
        reader_output_wait = (
            max(0.0, now - cam.analysis_reader_stdout_wait_started_mono)
            if cam.analysis_reader_stdout_wait_started_mono > 0
            else None
        )
        consumer_stage_age = (
            max(0.0, now - cam.analysis_consumer_stage_started_mono)
            if cam.analysis_consumer_stage_started_mono > 0 else None
        )
        consumer_inflight_age = (
            max(0.0, now - cam.analysis_consumer_active_started_mono)
            if cam.analysis_consumer_active_started_mono > 0 else None
        )
        frame_buffer = cam.analysis_frame_buffer
        queue_age = frame_buffer.oldest_age(now) if frame_buffer is not None else None
        latest_pipeline_drop = max(
            cam.analysis_pipeline_last_drop_mono,
            frame_buffer.last_drop_mono if frame_buffer is not None else 0.0,
        )
        recent_processing_drop = bool(
            latest_pipeline_drop > 0 and now - latest_pipeline_drop <= 60.0
        )
        reader_stage_age = (
            max(0.0, now - cam.analysis_reader_loop_stage_started_mono)
            if cam.analysis_reader_loop_stage_started_mono > 0
            else None
        )
        local_subscription = cam.analysis_reader_subscription
        source_tag_age = (
            max(0.0, now - local_subscription.live_mono)
            if local_subscription is not None and local_subscription.live and local_subscription.live_mono > 0
            else None
        )
        if not process_alive:
            reader_output_condition = "process_not_running"
        elif not task_running:
            reader_output_condition = "task_not_running"
        elif cam.analysis_reader_current_run_frames == 0:
            reader_output_condition = (
                "waiting_for_first_frame_timeout"
                if cam.analysis_reader_started_mono > 0
                and now - cam.analysis_reader_started_mono >= 30.0
                else "waiting_for_first_frame"
            )
        elif reader_output_frame_age is not None and reader_output_frame_age > frame_stale_after:
            if cam.analysis_consumer_stage == "inference":
                reader_output_condition = "frame_consumer_inference_busy"
            elif cam.analysis_consumer_stage == "processing_frame":
                reader_output_condition = "frame_processing_slow"
            elif local_subscription is not None and (
                local_subscription.overflowed
                or local_subscription.queue_depth >= local_subscription.queue_capacity
            ):
                reader_output_condition = "relay_decoder_backpressure"
            elif local_subscription is not None and not local_subscription.live:
                reader_output_condition = "relay_live_video_not_observed"
            elif local_subscription is not None and source_tag_age is not None and source_tag_age > frame_stale_after:
                reader_output_condition = "relay_video_input_stale"
            elif cam.analysis_reader_loop_stage == "waiting_for_stdout":
                if (
                    cam.analysis_reader_stdout_bytes_since_frame > 0
                    and reader_stdout_chunk_age is not None
                    and reader_stdout_chunk_age <= frame_stale_after
                ):
                    reader_output_condition = "ffmpeg_output_incomplete_frame"
                elif reader_output_wait is not None and reader_output_wait >= 30.0:
                    reader_output_condition = "ffmpeg_stdout_wait_timeout"
                else:
                    reader_output_condition = "ffmpeg_output_frame_stale"
            else:
                reader_output_condition = "ffmpeg_output_frame_stale"
        else:
            reader_output_condition = "output_recent"
        if cam.analysis_blocked:
            health_status = "failed" if cam.analysis_failure else "revalidating"
        elif task_running and process_alive and not consumer_fresh:
            uptime = now - cam.analysis_reader_started_mono if cam.analysis_reader_started_mono else 0.0
            health_status = (
                "starting"
                if cam.analysis_consumer_last_completed_mono <= 0 and uptime < 30.0
                else "stalled"
            )
        elif task_running and process_alive and (sustained_low_consumer_fps or recent_processing_drop):
            health_status = "degraded"
        elif task_running and process_alive:
            health_status = "active"
        elif task_running:
            health_status = "starting" if cam.analysis_status == "starting" else "reconnecting"
        elif process_alive:
            # A child process without its owning analyzer task is orphaned, not healthy.
            health_status = "failed"
        elif cam.analysis_failure:
            health_status = "failed"
        else:
            health_status = "stopped"
        if cam.analysis_blocked:
            reader_health = "failed" if cam.analysis_failure else "revalidating"
        elif not task_running:
            reader_health = "stopped"
        elif not process_alive:
            reader_health = "reconnecting"
        elif not reader_fresh:
            uptime = now - cam.analysis_reader_started_mono if cam.analysis_reader_started_mono else 0.0
            reader_health = "starting" if cam.analysis_reader_current_run_frames == 0 and uptime < 30.0 else "stalled"
        elif reader_fps is not None and reader_fps < target_fps * 0.75 and sample_span >= 10.0:
            reader_health = "degraded"
        else:
            reader_health = "active"
        analysis_active = (
            health_status in {"active", "degraded"}
            and not cam.analysis_blocked
            and cam.analysis_pending_generation is None
        )
        paired_relay_observed = getattr(cam.relay, "input_observed", None) if cam.relay else None
        paired_observed = paired_relay_observed or cam.profile_observed_paired
        active_input_observed = (
            cam.analysis_reader_input_observed
            if process_alive
            and cam.analysis_reader_analysis_generation == cam.analysis_generation
            else None
        )
        if process_alive and cam.analysis_reader_input_mode == "shared_flv" and relay:
            relay_input = getattr(relay, "input_observed", None)
            if relay_input:
                active_input_observed = {
                    **relay_input,
                    "source": "paired_rtsp_reader",
                    "readerGeneration": cam.analysis_reader_generation,
                    "analysisGeneration": cam.analysis_generation,
                    "profileMatched": None,
                }
        if active_input_observed:
            observed = active_input_observed
            observed_source = observed.get("source")
        elif selected and selected.observed:
            observed = selected.observed
            observed_source = (
                "onvif_profile_probe_cached"
                if (selected.playback or {}).get("cachedEvidenceStale")
                else "onvif_profile_probe"
            )
        elif paired_observed and (
            cam.analysis_mode != "profile" or (selected is not None and selected.matches_paired_stream)
        ):
            observed = paired_observed
            observed_source = "paired_stream_observation"
        else:
            observed = None
            observed_source = None
        declared = (
            {
                "encoding": selected.profile.encoding,
                "width": selected.profile.width,
                "height": selected.profile.height,
                "fps": selected.profile.fps or None,
                "bitrateKbps": selected.profile.bitrate_kbps or None,
            }
            if selected
            else {
                "encoding": None,
                "width": cam.width,
                "height": cam.height,
                "fps": cam.fps,
                "bitrateKbps": None,
            }
        )
        mismatch_fields: dict[str, bool] = {}
        if selected is not None:
            mismatch_declared = {
                "codec": selected.profile.encoding,
                "width": selected.profile.width,
                "height": selected.profile.height,
                "fps": selected.profile.fps,
                "bitrateKbps": selected.profile.bitrate_kbps,
            }
        else:
            mismatch_declared = {
                "codec": None,
                "width": cam.width,
                "height": cam.height,
                "fps": cam.fps,
                "bitrateKbps": None,
            }
        if observed is not None:
            for key, declared_value in mismatch_declared.items():
                observed_value = observed.get(key)
                if declared_value is None or observed_value is None:
                    continue
                if key == "codec":
                    mismatch_fields[key] = (
                        str(declared_value).casefold().replace(".", "")
                        != str(observed_value).casefold().replace(".", "")
                    )
                elif key == "fps":
                    mismatch_fields[key] = abs(float(declared_value) - float(observed_value)) > 0.5
                else:
                    mismatch_fields[key] = declared_value != observed_value
        profiles = [
            {
                "profileId": self._analysis_profile_id(cam, option),
                "name": option.profile.name or option.profile.token,
                "status": self._profile_public_status(option),
                "discovered": True,
                "matchesPairedStream": option.matches_paired_stream,
                "sourceMatched": self._profile_source_matched(cam, option),
                "eligibilityReason": self._profile_eligibility_reason(cam, option),
                "playable": (option.playback or {}).get("status") == "playable"
                and not (option.playback or {}).get("cachedEvidenceStale"),
                "viewCompatible": option.view_compatible,
                "selected": configured_token == option.profile.token,
                "active": analysis_active
                and cam.analysis_mode == "profile"
                and cam.analysis_profile_token == option.profile.token,
                "declared": {
                    "encoding": option.profile.encoding,
                    "width": option.profile.width,
                    "height": option.profile.height,
                    "fps": option.profile.fps or None,
                    "bitrateKbps": option.profile.bitrate_kbps or None,
                    "audio": option.profile.has_audio,
                },
                "observed": (
                    option.observed
                    if (option.playback or {}).get("cachedEvidenceStale")
                    else paired_observed if option.matches_paired_stream else option.observed
                ),
                "observedAt": (
                    ((option.observed if (option.playback or {}).get("cachedEvidenceStale")
                      else paired_observed if option.matches_paired_stream else option.observed) or {}).get("observedAt")
                ),
                "playback": option.playback,
            }
            for option in cam.profile_catalog
        ]
        # Keep the legacy mismatch fields/boolean unchanged for API clients.
        # Bitrate is variable in normal RTSP output, so expose it separately as
        # an advisory while retaining codec, geometry and FPS as structural
        # input mismatches in the new field.
        advisory_mismatch_fields = {
            key: value for key, value in mismatch_fields.items() if key == "bitrateKbps"
        }
        structural_mismatch_fields = {
            key: value for key, value in mismatch_fields.items() if key != "bitrateKbps"
        }
        profile_id = self._analysis_profile_id(cam, selected) if selected else None
        output_width, output_height = cam.analysis_output_resolution or (None, None)
        inference_samples = [
            elapsed_ms for sampled_at, elapsed_ms in cam.analysis_inference_times
            if now - sampled_at <= 300.0
        ]
        recent_inference_times = [
            sampled_at for sampled_at, _ in cam.analysis_inference_times
            if now - sampled_at <= 60.0
        ]
        inference_fps = (
            round(
                (len(recent_inference_times) - 1)
                / (recent_inference_times[-1] - recent_inference_times[0]),
                2,
            )
            if len(recent_inference_times) > 1
            and recent_inference_times[-1] > recent_inference_times[0]
            else None
        )
        sorted_inference = sorted(inference_samples)
        event_loop_lag_samples = self._event_loop_lag_samples
        while event_loop_lag_samples and now - event_loop_lag_samples[0][0] > 60.0:
            event_loop_lag_samples.popleft()

        def inference_percentile(fraction: float) -> float | None:
            if not sorted_inference:
                return None
            index = min(len(sorted_inference) - 1, max(0, math.ceil(fraction * len(sorted_inference)) - 1))
            return round(sorted_inference[index], 2)

        if health_status == "stalled":
            status_reason = (
                "analysis_consumer_stale" if reader_health == "active" else "frame_stale"
            )
        elif health_status == "degraded":
            status_reason = (
                "processing_overload" if recent_processing_drop else "analysis_fps_below_target"
            )
        elif process_alive and not task_running:
            status_reason = "reader_task_stopped"
        elif health_status in {"failed", "reconnecting"}:
            status_reason = cam.analysis_failure or cam.analysis_reader_last_failure
        else:
            status_reason = None

        detector_status = self.detector.status() if hasattr(self.detector, "status") else {}
        media_route = self._resolve_media_route(cam)
        configured_option = next(
            (item for item in cam.profile_catalog if item.profile.token == configured_token), None
        )
        configured_id = self._analysis_profile_id(cam, configured_option) if configured_option else None
        return {
            "schemaVersion": 1,
            "deviceId": cam.device_id,
            "pairingGeneration": cam.profile_generation,
            "pairingSessionId": cam.pairing_session_id,
            "recordingInputId": self._media_input_id(media_route.recording_url),
            "previewInputId": self._media_input_id(media_route.preview_url),
            "analysisInputId": None if switching else self._media_input_id(media_route.analysis_url),
            "requestedAnalysisInputId": self._media_input_id(media_route.analysis_url) if switching else None,
            "readerInputId": cam.analysis_reader_input_id if process_alive else None,
            "analysisRouteWaitReason": media_route.wait_reason,
            "analysisSwitchPending": cam.analysis_pending_generation is not None,
            "counterEpoch": cam.counter_epoch,
            "analysisGeneration": cam.analysis_generation,
            "readerAnalysisGeneration": cam.analysis_reader_analysis_generation,
            "mode": ("profile" if configured_token else "follow_protect") if switching else cam.analysis_mode,
            "requestedProfileToken": cam.analysis_profile_token if switching else None,
            "activeAnalysisStream": (
                "onvif_profile" if cam.analysis_mode == "profile" else "protect_paired"
            ) if analysis_active else None,
            "selectedAnalysisProfile": configured_id or (
                "follow_protect_paired_stream" if not configured_token else configured_token
            ),
            "activeAnalysisProfile": (
                profile_id if analysis_active and cam.analysis_mode == "profile" else None
            ),
            "selectedProfileToken": configured_token,
            "activeProfileToken": (
                cam.analysis_profile_token
                if analysis_active and cam.analysis_mode == "profile"
                else None
            ),
            "status": health_status,
            "readerHealthStatus": reader_health,
            "analysisHealthStatus": health_status,
            "statusReason": status_reason,
            "analysisEventLoopLagScope": "service",
            "analysisEventLoopLagLastMs": (
                round(event_loop_lag_samples[-1][1], 2) if event_loop_lag_samples else None
            ),
            "analysisEventLoopLagP95Ms": self._duration_percentile(
                event_loop_lag_samples, now, 0.95,
            ),
            "analysisEventLoopLagSampleCount": len(event_loop_lag_samples),
            "failure": cam.analysis_failure or (
                "reader_task_stopped" if process_alive and not task_running else None
            ),
            "switchFailure": cam.analysis_switch_failure,
            "readerRunning": process_alive,
            "readerProcessAlive": process_alive,
            "readerTaskRunning": task_running,
            "readerPid": getattr(process, "pid", None) if process_alive else None,
            "readerGeneration": cam.analysis_reader_generation,
            "readerStartedAt": cam.analysis_reader_started_at,
            "readerLastRestartAt": cam.analysis_reader_last_restart_at,
            "readerLastExitAt": cam.analysis_reader_last_exit_at,
            "readerLastExitCode": cam.analysis_reader_last_exit_code,
            "readerLastExitGeneration": cam.analysis_reader_last_exit_generation,
            "readerLastExitPid": cam.analysis_reader_last_exit_pid,
            "readerLastExitSignal": cam.analysis_reader_last_exit_signal,
            "readerLastExitInitiator": cam.analysis_reader_last_exit_initiator,
            "readerLastExitSource": cam.analysis_reader_last_exit_source,
            "readerLastCleanupRequested": cam.analysis_reader_last_cleanup_requested,
            "readerLastCleanupDurationMs": cam.analysis_reader_last_cleanup_duration_ms,
            "readerLastReconnectDurationMs": cam.analysis_reader_last_reconnect_duration_ms,
            "readerLastReconnectAt": cam.analysis_reader_last_reconnect_at,
            "readerRecoveryWaitSeconds": (
                round(max(0.0, now - cam.analysis_reader_last_unexpected_exit_mono), 2)
                if cam.analysis_reader_last_unexpected_exit_mono > 0
                else None
            ),
            "readerLastRunSeconds": cam.analysis_reader_last_run_seconds,
            "readerLastRunFrames": cam.analysis_reader_last_run_frames,
            "readerLastOutputFrameAgeAtStopSeconds": (
                cam.analysis_reader_last_output_frame_age_at_stop_seconds
            ),
            "readerLastStderrCategory": cam.analysis_reader_last_stderr_category,
            "readerLastException": cam.analysis_reader_last_exception,
            "readerLastFailure": cam.analysis_reader_last_failure,
            "readerFirstFrameLatencyMs": cam.analysis_reader_first_frame_ms,
            "readerLastFrameAgeSeconds": round(frame_age, 2) if frame_age is not None else None,
            "readerCurrentGenerationFrameCount": cam.analysis_reader_current_run_frames,
            "readerCurrentGenerationFps": reader_fps,
            "readerOutputFpsObserved": reader_fps,
            "readerOutputFrameAt": cam.analysis_reader_current_output_frame_at,
            "readerOutputFrameAgeSeconds": (
                round(reader_output_frame_age, 2) if reader_output_frame_age is not None else None
            ),
            "readerOutputCondition": reader_output_condition,
            "readerLoopStage": cam.analysis_reader_loop_stage,
            "readerLoopStageAgeSeconds": round(reader_stage_age, 2) if reader_stage_age is not None else None,
            "readerActiveOperation": cam.analysis_reader_current_operation,
            "readerProcessingDurationMs": (
                round(consumer_stage_age * 1000, 2)
                if consumer_stage_age is not None
                and cam.analysis_consumer_stage in {"inference", "processing_frame"}
                else None
            ),
            "analysisConsumerStage": cam.analysis_consumer_stage,
            "analysisConsumerStageAgeSeconds": (
                round(consumer_stage_age, 2) if consumer_stage_age is not None else None
            ),
            "analysisConsumerActiveSequence": cam.analysis_consumer_active_sequence,
            "analysisConsumerInflightAgeSeconds": (
                round(consumer_inflight_age, 2) if consumer_inflight_age is not None else None
            ),
            "analysisConsumerActiveFrameAgeSeconds": (
                round(max(0.0, now - cam.analysis_consumer_active_frame_received_mono), 3)
                if cam.analysis_consumer_active_frame_received_mono > 0 else None
            ),
            "analysisConsumerLastFrameAgeMs": cam.analysis_consumer_last_frame_age_ms,
            "analysisConsumerLastCompletedAgeSeconds": (
                round(consumer_age, 2) if consumer_age is not None else None
            ),
            "analysisConsumerLastError": cam.analysis_consumer_last_error,
            "analysisFrameQueuePolicy": "latest_biased_fifo",
            "analysisQueueCapacityFrames": (
                frame_buffer.max_frames if frame_buffer is not None else None
            ),
            "analysisMaxProcessingSeconds": (
                frame_buffer.max_processing_seconds if frame_buffer is not None else None
            ),
            "analysisMaxResultAgeSeconds": (
                frame_buffer.max_age_seconds + frame_buffer.max_processing_seconds
                if frame_buffer is not None else None
            ),
            "analysisQueueCapacityBytes": (
                frame_buffer.max_bytes if frame_buffer is not None else None
            ),
            "analysisQueuePeakDepth": (
                frame_buffer.peak_pending_count if frame_buffer is not None else 0
            ),
            "analysisQueuePeakBytes": (
                frame_buffer.peak_pending_bytes if frame_buffer is not None else 0
            ),
            "analysisQueueMaxFrameAgeSeconds": (
                frame_buffer.max_age_seconds if frame_buffer is not None else None
            ),
            "analysisQueueDepth": frame_buffer.pending_count if frame_buffer is not None else 0,
            "analysisQueueBytes": frame_buffer.pending_bytes if frame_buffer is not None else 0,
            "analysisQueueOldestAgeSeconds": (
                round(queue_age, 3) if queue_age is not None else None
            ),
            "analysisFramesReceived": frame_buffer.offered if frame_buffer is not None else 0,
            "analysisFramesQueued": frame_buffer.enqueued if frame_buffer is not None else 0,
            "analysisFramesDequeued": frame_buffer.dequeued if frame_buffer is not None else 0,
            "analysisFramesInFlight": int(cam.analysis_consumer_active_sequence is not None),
            "analysisFramesCompleted": frame_buffer.completed if frame_buffer is not None else 0,
            "analysisFramesDropped": (
                sum(frame_buffer.dropped.values()) if frame_buffer is not None else 0
            ),
            "analysisFramesDroppedByReason": (
                dict(frame_buffer.dropped) if frame_buffer is not None else {}
            ),
            "analysisSnapshotCacheFrames": (
                cam.snapshot_frames.cached_frames if cam.snapshot_frames is not None else 0
            ),
            "analysisSnapshotCacheBytes": (
                cam.snapshot_frames.cached_bytes if cam.snapshot_frames is not None else 0
            ),
            "analysisSnapshotDropsOversize": (
                cam.snapshot_frames.dropped_oversize
                if cam.snapshot_frames is not None else cam.analysis_snapshot_dropped_oversize
            ),
            "analysisSnapshotDropsForLimit": (
                cam.snapshot_frames.dropped_for_limit
                if cam.snapshot_frames is not None else cam.analysis_snapshot_dropped_for_limit
            ),
            "readerStdoutChunkAgeSeconds": (
                round(reader_stdout_chunk_age, 2) if reader_stdout_chunk_age is not None else None
            ),
            "readerStdoutChunkAt": cam.analysis_reader_last_stdout_chunk_at,
            "readerStdoutReadWaitSeconds": (
                round(reader_output_wait, 2) if reader_output_wait is not None else None
            ),
            "readerStdoutLastReadWaitMs": cam.analysis_reader_last_stdout_read_wait_ms,
            "readerStdoutLastChunkBytes": cam.analysis_reader_last_stdout_chunk_bytes,
            "readerStdoutChunkCount": cam.analysis_reader_stdout_chunks,
            "readerStdoutBytesSinceFrame": cam.analysis_reader_stdout_bytes_since_frame,
            "readerPendingOutputBytes": cam.analysis_reader_pending_output_bytes,
            "readerInputMode": cam.analysis_reader_input_mode,
            "readerInputPacketVisibility": self._reader_input_packet_visibility(cam),
            "readerSourceVideoTagAgeSeconds": round(source_tag_age, 2) if source_tag_age is not None else None,
            "readerRelayQueueDepth": local_subscription.queue_depth if local_subscription else None,
            "readerRelayQueueBytes": local_subscription.queued_bytes if local_subscription else None,
            "readerRelayQueueCapacity": local_subscription.queue_capacity if local_subscription else None,
            "readerRestarts": cam.analysis_reader_restarts,
            "analysisInputRelayRestarts": cam.analysis_relay_restarts + (relay.restarts if relay else 0),
            "protectRelayRestarts": cam.relay.restarts if cam.relay else 0,
            "readerQueueOverflows": cam.analysis_reader_queue_overflows,
            "readerRelayRunning": bool(relay and relay.running),
            "fallbackCount": cam.analysis_fallback_count,
            "lastSwitch": cam.analysis_last_switch,
            "declared": declared,
            "observed": observed,
            "observedAt": (observed or {}).get("observedAt"),
            "observedSource": observed_source,
            "activeReaderObserved": active_input_observed,
            "probeObserved": selected.observed if selected else None,
            "probePlayback": selected.playback if selected else None,
            "probeEvidenceStale": bool(selected and (selected.playback or {}).get("cachedEvidenceStale")),
            "protectDeclared": {
                "encoding": None,
                "width": cam.width,
                "height": cam.height,
                "fps": cam.fps,
                "bitrateKbps": None,
                "audio": cam.audio,
            },
            "observedPairedStream": paired_observed,
            "profileDiscoveryStatus": cam.profile_discovery_status,
            "profileDiscoveryTimestamp": cam.profile_last_refresh,
            "profileRefreshAttempt": cam.profile_last_refresh_attempt,
            "profileRefreshTrigger": cam.profile_last_refresh_trigger,
            "profileNextRefresh": cam.profile_next_refresh,
            "profileCatalogFresh": not cam.profile_catalog_stale,
            "availableProfiles": profiles,
            "inputResolution": {
                "width": (observed or {}).get("width"),
                "height": (observed or {}).get("height"),
                "sampleAspectRatio": (observed or {}).get("sampleAspectRatio"),
                "displayAspectRatio": (observed or {}).get("displayAspectRatio"),
            },
            "analysisResolution": {"width": output_width, "height": output_height},
            "analysisResolutionMeasuredAt": cam.analysis_output_measured_at,
            "analysisMaxWidth": self._effective_analysis_width(cam),
            "analysisFpsTarget": target_fps,
            "sourceFpsNominal": nominal_fps,
            "analysisSourceRateLimited": source_limited,
            "configuredAnalysisFps": cam.analysis_detect_fps,
            "configuredAnalysisMaxWidth": cam.analysis_max_width,
            "configuredSnapshotMaxWidth": cam.analysis_snapshot_max_width,
            "effectiveSnapshotMaxWidth": self._effective_snapshot_width(cam),
            "effectivePackageDetection": self._effective_package_enabled(cam)
            and "package" in cam.enabled_types,
            "configuredPackageDetection": cam.package_detection_override,
            "effectiveLprProvider": self._effective_lpr_provider(cam),
            "configuredLprProvider": cam.lpr_provider_override,
            "friendlyNameOverride": cam.friendly_name_override,
            "analysisFpsObserved": observed_fps,
            "analysisConsumerFpsObserved": consumer_fps,
            "analysisConsumerFpsWindowSeconds": 60,
            "analysisConsumerFpsWindowSampleCount": len(consumer_frame_times),
            "analysisConsumerFpsWindowSpanSeconds": round(consumer_sample_span, 2),
            "analysisConsumerProcessingLastMs": cam.analysis_consumer_last_processing_ms,
            "analysisConsumerQueueWaitP50Ms": self._duration_percentile(
                cam.analysis_consumer_queue_waits_ms, now, 0.50,
            ),
            "analysisConsumerQueueWaitP95Ms": self._duration_percentile(
                cam.analysis_consumer_queue_waits_ms, now, 0.95,
            ),
            "analysisConsumerProcessingP50Ms": self._duration_percentile(
                cam.analysis_consumer_processing_ms, now, 0.50,
            ),
            "analysisConsumerProcessingP95Ms": self._duration_percentile(
                cam.analysis_consumer_processing_ms, now, 0.95,
            ),
            "analysisFpsWindowSeconds": 60,
            "analysisFpsWindowSampleCount": len(frame_times),
            "analysisFpsWindowSpanSeconds": round(sample_span, 2),
            "analysisFpsDegradedThreshold": round(health_target_fps * 0.75, 2),
            "analysisFrameStaleThresholdSeconds": round(frame_stale_after, 2),
            "inferenceFpsObserved": inference_fps,
            "inferenceCount": cam.analysis_inference_runs,
            "inferenceFailures": cam.analysis_inference_failures,
            "inferenceLastMs": cam.analysis_inference_last_ms,
            "inferenceP50Ms": inference_percentile(0.50),
            "inferenceP95Ms": inference_percentile(0.95),
            "packageInferenceCount": cam.package_inference_runs,
            "packageInferenceAttempts": cam.package_inference_attempts,
            "packageInferenceFailures": cam.package_inference_failures,
            "packageInferenceLastMs": cam.package_inference_last_ms,
            "packageInferenceP50Ms": self._duration_percentile(cam.package_inference_times, now, 0.50),
            "packageInferenceP95Ms": self._duration_percentile(cam.package_inference_times, now, 0.95),
            "lprInferenceCount": cam.lpr_inference_runs,
            "lprInferenceFailures": cam.lpr_inference_failures,
            "lprInferenceLastMs": cam.lpr_inference_last_ms,
            "lprInferenceP50Ms": self._duration_percentile(cam.lpr_inference_times, now, 0.50),
            "lprInferenceP95Ms": self._duration_percentile(cam.lpr_inference_times, now, 0.95),
            "decoderBackend": cam.hwaccel_backend,
            "inferenceProvider": getattr(self.detector, "active_provider", "unknown"),
            "modelReady": bool(getattr(self.detector, "ready", False)),
            "modelStatus": detector_status,
            "analysisLagMs": cam.recent_analyzer_lag_ms(now),
            "frameCount": cam.frames_analyzed,
            "detectionCount": cam.detections_processed,
            "eventCount": cam.events_emitted,
            "basicEventEvidence": {
                "supported": ["person", "vehicle", "animal"],
                "enabled": sorted(self._tracker_types(cam) & {"person", "vehicle", "animal"}),
                "recognized": {kind: cam.basic_detection_counts[kind] for kind in ("person", "vehicle", "animal")},
                "sentEnter": {kind: cam.basic_sent_enter_counts[kind] for kind in ("person", "vehicle", "animal")},
                "protectReceived": None,
                "recordingVerified": None,
            },
            "streamMismatch": any(mismatch_fields.values()) if mismatch_fields else None,
            "streamMismatchFields": mismatch_fields or None,
            "streamStructuralMismatch": (
                any(structural_mismatch_fields.values()) if structural_mismatch_fields else None
            ),
            "streamAdvisoryFields": advisory_mismatch_fields or None,
        }

    @staticmethod
    def _reader_input_packet_visibility(cam: PairedCameraState) -> str | None:
        if cam.analysis_reader_input_mode == "direct_rtsp":
            return "not_exposed_by_ffmpeg_pipe"
        if cam.analysis_reader_input_mode == "shared_flv":
            return "relay_video_tags_observed"
        return None

    @staticmethod
    def _analysis_profile_id(
        cam: PairedCameraState, option: OnvifProfileStream | None
    ) -> str | None:
        source_token = (
            option.profile.source_token if option is not None else cam.analysis_source_token
        )
        profile_token = (
            option.profile.token if option is not None else cam.analysis_profile_token
        )
        if not source_token or not profile_token:
            return None
        key = f"{cam.device_id}\0{source_token}\0{profile_token}"
        return hashlib.sha256(key.encode("utf-8")).hexdigest()[:24]

    @staticmethod
    def _warn_analyzer_overflow(cam: PairedCameraState) -> None:
        now = time.monotonic()
        warned_at = cam.analyzer_overflow_warned_at
        if warned_at is not None and now - warned_at < ANALYZER_OVERFLOW_WARN_INTERVAL_S:
            return
        cam.analyzer_overflow_warned_at = now
        LOG.warning(
            "AI Port analysis for %s fell behind live video, so Keystone dropped the queued video "
            "and missed any detections in it. This host decodes and analyzes video slower than "
            "real time: turn on hardware acceleration, set aiport.detector_variant: yolox_tiny and "
            "aiport.analyze_max_width: 640, or pair fewer cameras.",
            cam.device_id,
        )

    async def _emit_camera_ready(self, cam: PairedCameraState) -> None:
        dev_id = cam.device_id
        await asyncio.sleep(0.25)
        if self._cameras.get(dev_id) is not cam:
            return
        await self._send_msg(
            "EventFeatureFlagsUpdated",
            {
                "deviceID": dev_id,
                **self._features_payload(has_audio=cam.audio),
            },
        )
        await asyncio.sleep(0.25)
        if self._cameras.get(dev_id) is not cam:
            return
        await self._send_msg(
            "EventAIPortStatus",
            {
                "deviceID": dev_id,
                "isStreaming": True,
                "isSmartDetectReady": True,
                "isAudioEventReady": bool(cam.audio and self.supported_audio_types),
            },
        )
        LOG.info("Emitted EventFeatureFlagsUpdated + EventAIPortStatus ready for %s", dev_id)
        # Re-emit feature flags once after pairing settles in case isPairedWithAiPort toggled after start
        await asyncio.sleep(2.5)
        if self._cameras.get(dev_id) is cam and self.connected:
            await self._send_msg(
                "EventFeatureFlagsUpdated",
                {
                    "deviceID": dev_id,
                    **self._features_payload(has_audio=cam.audio),
                },
            )

    async def _handle_change_video_settings(self, payload: dict[str, Any]) -> dict[str, Any]:
        dev_id = str(payload.get("deviceID") or "").strip().upper()
        video = payload.get("video") if isinstance(payload.get("video"), dict) else {}
        cam = self._cameras.get(dev_id) if dev_id else None

        if cam is not None:
            # Protect opens video1 (High/recording), video2 (Medium/live grid) and video3 (Low)
            # via separate ChangeVideoSettings RPCs. Maintain all active channel sinks concurrently
            # on one shared RTSP -> FLV fan-out relay so live view and recording never kill each
            # other.
            route = self._resolve_media_route(cam)
            for ch_key in ("video1", "video2", "video3"):
                ch_cfg = video.get(ch_key)
                if not isinstance(ch_cfg, dict):
                    continue
                avs = ch_cfg.get("avSerializer") if isinstance(ch_cfg.get("avSerializer"), dict) else {}
                dests = avs.get("destinations") if isinstance(avs.get("destinations"), list) else []
                params = avs.get("parameters") if isinstance(avs.get("parameters"), dict) else {}
                if not dests:
                    continue
                dest = str(dests[0])
                ordinal = {"video1": 0, "video2": 1, "video3": 2}[ch_key]
                prev_stream = cam.channels[ch_key][1] if ch_key in cam.channels else f"{dev_id}_{ordinal}"
                stream_name = str(params.get("streamName") or prev_stream)

                if dest.startswith("file:///dev/null"):
                    cam.channels.pop(ch_key, None)
                    if cam.relay is not None:
                        cam.relay.remove_channel(ch_key)
                    if cam.substream_relay is not None:
                        sub_bytes = cam.substream_relay.bytes_sent
                        if (
                            cam.substream_relay.remove_channel(ch_key)
                            and not cam.substream_relay.active_channels
                        ):
                            cam.substream_bytes_sent += sub_bytes
                elif ch_key in _SUBSTREAM_CHANNELS and route.preview_url != route.recording_url:
                    cam.channels[ch_key] = (dest, stream_name)
                    if cam.relay is not None:
                        cam.relay.remove_channel(ch_key)
                    sub_relay = await self._ensure_substream_relay(cam)
                    sub_relay.set_channel(ch_key, dest, stream_name)
                    sub_relay.start()
                else:
                    cam.channels[ch_key] = (dest, stream_name)
                    if cam.relay is None or cam.relay.rtsp_url != cam.stream_url:
                        if cam.relay is not None:
                            await cam.relay.stop()
                        cam.relay = self._create_camera_relay(cam)
                        cam.relay.start()
                    else:
                        cam.relay.set_channel(ch_key, dest, stream_name)
                        cam.relay.start()

            if (
                cam.substream_relay is not None
                and not cam.substream_relay.active_channels
                and not cam.substream_relay.has_local_consumers
            ):
                await self._stop_substream_relay(cam)
            if (
                cam.relay is not None
                and not cam.relay.active_channels
                and not cam.relay.has_local_consumers
            ):
                await cam.relay.stop()
                cam.relay = None

            # Keep legacy primary fields aligned with video1 (or first active channel) for status()
            primary_key = "video1" if "video1" in cam.channels else next(iter(cam.channels), "")
            if primary_key:
                cam.relay_channel = primary_key
                cam.destination, cam.stream_name = cam.channels[primary_key]
            else:
                cam.destination = ""
                cam.stream_name = ""

            v1_dest, v1_stream = cam.channels.get("video1", ("", f"{dev_id}_0"))
            v2_dest, v2_stream = cam.channels.get("video2", ("", f"{dev_id}_1"))
            v3_dest, v3_stream = cam.channels.get("video3", ("", f"{dev_id}_2"))
            return {
                "audio": self._audio_settings_payload(enabled=cam.audio),
                "video": {
                    "video1": self._video_channel_payload(
                        name="video1",
                        width=cam.width,
                        height=cam.height,
                        fps=cam.fps,
                        max_bitrate=6000000,
                        stream_id=1,
                        stream_ordinal=0,
                        destination=v1_dest,
                        stream_name=v1_stream,
                    ),
                    "video2": self._video_channel_payload(
                        name="video2",
                        width=cam.substream_width or min(1280, cam.width),
                        height=cam.substream_height or min(720, cam.height),
                        fps=cam.substream_fps or cam.fps,
                        max_bitrate=2500000,
                        stream_id=2,
                        stream_ordinal=1,
                        destination=v2_dest,
                        stream_name=v2_stream,
                    ),
                    "video3": self._video_channel_payload(
                        name="video3",
                        width=min(640, cam.width),
                        height=min(360, cam.height),
                        fps=cam.fps,
                        max_bitrate=1000000,
                        stream_id=3,
                        stream_ordinal=2,
                        destination=v3_dest,
                        stream_name=v3_stream,
                    ),
                },
                "deviceID": dev_id,
            }

        # Provisioning response when Protect queries default video settings on the AI Port itself
        return {
            "audio": self._audio_settings_payload(enabled=True),
            "video": {
                "video1": self._video_channel_payload(
                    name="video1",
                    width=1920,
                    height=1080,
                    fps=25,
                    max_bitrate=6000000,
                    stream_id=1,
                    stream_ordinal=0,
                ),
                "video2": self._video_channel_payload(
                    name="video2",
                    width=1280,
                    height=720,
                    fps=25,
                    max_bitrate=2500000,
                    stream_id=2,
                    stream_ordinal=1,
                ),
                "video3": self._video_channel_payload(
                    name="video3",
                    width=640,
                    height=360,
                    fps=25,
                    max_bitrate=1000000,
                    stream_id=3,
                    stream_ordinal=2,
                ),
            },
        }

    def _handle_smart_detect_settings(self, payload: dict[str, Any]) -> dict[str, Any]:
        dev_id = str(payload.get("deviceID") or "").strip().upper()
        cam = self._cameras.get(dev_id)
        if cam is not None:
            obj_types = payload.get("objectTypes")
            if obj_types is None:
                obj_types = payload.get("enableSmartDetect")
            if isinstance(obj_types, list):
                supported = (
                    SMART_DETECT_OBJECT_TYPES | {"face"}
                    if self.native_faces_enabled
                    else SMART_DETECT_OBJECT_TYPES
                )
                allowed = {str(t) for t in obj_types if str(t) in supported}
                cam.enabled_types = allowed
                if "package" not in allowed and cam.package_state is not None:
                    cam.package_state.reset()
                if cam.tracker is not None:
                    cam.tracker.allowed_types = self._tracker_types(cam)
            if "zones" in payload and isinstance(payload.get("zones"), dict):
                cam.zones = parse_protect_zones(payload["zones"])
                if cam.tracker is not None:
                    cam.tracker.zones = list(cam.zones)
            if "excludeZones" in payload and isinstance(payload.get("excludeZones"), dict):
                cam.exclude_zones = parse_protect_zones(payload["excludeZones"])
                if cam.tracker is not None:
                    cam.tracker.exclude_zones = list(cam.exclude_zones)
            # Protect sends {} (or []) when every line / loiter zone is removed -> clear them
            if "lines" in payload and isinstance(payload.get("lines"), (dict, list)):
                cam.lines = parse_protect_lines(payload["lines"])
                if cam.tracker is not None:
                    cam.tracker.set_lines(list(cam.lines))
            if "loiterZones" in payload and isinstance(payload.get("loiterZones"), (dict, list)):
                cam.loiter_zones = parse_protect_loiter_zones(payload["loiterZones"])
                if cam.tracker is not None:
                    cam.tracker.set_loiter_zones(list(cam.loiter_zones))
        return payload

    def _resolve_uri_camera(self, uri: str) -> tuple[PairedCameraState | None, bool]:
        """Resolve a camera referenced in ``uri``; returns ``(camera, uri_had_camera_hint)``.

        When the URI explicitly targets a camera (via ``/camera/<id>``, camera/device query
        params, or a 12-hex MAC token) that is no longer paired, ``uri_had_camera_hint`` is
        True and ``camera`` is None so callers return 404 instead of serving another camera.
        """
        parsed = urlsplit(uri)
        qs = parse_qs(parsed.query)
        for key, vals in qs.items():
            if key.lower() in {"cameraid", "deviceid", "mac"} and vals:
                hint = vals[0].strip().upper()
                if hint:
                    return self._cameras.get(hint), True
        seg = _URI_CAMERA_SEGMENT_RE.search(parsed.path)
        if seg:
            hint = seg.group(1).strip().upper()
            if hint:
                return self._cameras.get(hint), True
        target = f"{parsed.path}?{parsed.query}".upper()
        for cid, cam in self._cameras.items():
            key = cid.upper()
            if key and re.search(rf"(?<![A-Z0-9]){re.escape(key)}(?![A-Z0-9])", target):
                return cam, True
        if _URI_MAC_TOKEN_RE.search(parsed.path.upper()):
            return None, True
        return None, False

    async def _handle_get_request(self, payload: dict[str, Any]) -> dict[str, Any]:
        what = str(payload.get("what") or "")
        uri = str(payload.get("uri") or "")
        filename = str(payload.get("filename") or "")
        dev_id = str(payload.get("deviceID") or "").strip().upper()

        if not uri:
            return {"status": "error", "statusCode": 400}

        quality = str(payload.get("quality") or "")
        jpeg_bytes: bytes | None = None
        if filename:
            jpeg_bytes = self.snapshots.get(filename)
        else:
            if dev_id:
                cam = self._cameras.get(dev_id)
            else:
                cam, uri_scoped = self._resolve_uri_camera(uri)
                if cam is None and not uri_scoped:
                    if what == "snapshot":
                        cam = next((c for c in self._cameras.values() if c.latest_frame), None)
                    elif what == "smartDetectZoneSnapshot" and len(self._cameras) == 1:
                        cam = next(iter(self._cameras.values()))
            if cam is not None:
                if what == "snapshot" and quality == "max":
                    jpeg_bytes = await self._max_snapshot(cam)
                else:
                    jpeg_bytes = cam.latest_frame

        if not jpeg_bytes:
            LOG.warning(
                "GetRequest miss (what=%s quality=%s filename=%s deviceID=%s)",
                what, quality, filename, dev_id,
            )
            return {"status": "error", "statusCode": 404}

        await self._upload_snapshot(uri, jpeg_bytes, filename or "snapshot.jpg")
        return {"status": "ok", "statusCode": 200}

    async def _max_snapshot(self, cam: PairedCameraState) -> bytes | None:
        """Source-resolution JPEG for a ``quality=max`` snapshot, from the running analyzer if possible.

        A second RTSP session fails on cameras that cap concurrent sessions or reach a keyframe
        slower than the capture timeout, so it is only opened when the analyzer's snapshot output
        is narrower than the camera.
        """
        full, _ = self._live_analyzer_frames(cam)
        if full and cam.width <= self._effective_snapshot_width(cam):
            return full
        if jpeg := await self._source_snapshot(cam):
            return jpeg
        # A smaller live frame beats a 404; a stalled analyzer's last frame would show an old scene.
        full, detector = self._live_analyzer_frames(cam)
        return full or detector or None

    @staticmethod
    def _live_analyzer_frames(cam: PairedCameraState) -> tuple[bytes, bytes]:
        """The analyzer's newest (snapshot-size, detector-size) JPEGs; empty once it has stalled."""
        if time.monotonic() - cam.latest_frame_at > LIVE_FRAME_MAX_AGE_S:
            return b"", b""
        return (cam.snapshot_frames.latest if cam.snapshot_frames else b""), cam.latest_frame

    async def _source_snapshot(self, cam: PairedCameraState) -> bytes | None:
        """Decode one unscaled JPEG, preferring a keyframe from the shared reader."""
        if cam.stopping_pipelines:
            return None
        task = asyncio.create_task(self._capture_source_snapshot(cam))
        cam.snapshot_tasks.add(task)
        try:
            return await task
        except asyncio.CancelledError:
            # Camera teardown can cancel a capture without cancelling the RPC handler.
            waiter = asyncio.current_task()
            if waiter is not None and waiter.cancelling():
                raise
            return None
        finally:
            cam.snapshot_tasks.discard(task)

    async def _capture_source_snapshot(self, cam: PairedCameraState) -> bytes | None:
        proc = None
        source_url = self._analysis_stream_url(cam)
        try:
            if cam.analysis_blocked:
                return None
            relay = self._local_analysis_flv_relay(cam)
            keyframe = (
                await relay.snapshot_keyframe_flv(max_age=LIVE_FRAME_MAX_AGE_S)
                if relay is not None
                else None
            )
            input_args = (
                ["-f", "flv", "-i", "pipe:0"] if keyframe is not None
                else ["-rtsp_transport", "tcp", "-i", source_url]
            )
            proc = await asyncio.create_subprocess_exec(
                self.config.ffmpeg_path, "-nostdin", "-loglevel", "error",
                *input_args, "-map", "0:v:0", "-frames:v", "1", "-q:v", "2",
                "-f", "image2pipe", "-vcodec", "mjpeg", "pipe:1",
                stdin=asyncio.subprocess.PIPE if keyframe is not None else None,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
            async with asyncio.timeout(SOURCE_SNAPSHOT_TIMEOUT_S):
                data, err = await proc.communicate(keyframe)
            if proc.returncode == 0 and data.startswith(b"\xff\xd8") and data.endswith(b"\xff\xd9"):
                return data
            tail = " | ".join(err.decode(errors="replace").strip().splitlines()[-3:])
            failure = f"ffmpeg exit {proc.returncode}: {tail or 'no JPEG'}"
        except TimeoutError:
            failure = f"no frame within {SOURCE_SNAPSHOT_TIMEOUT_S:g}s"
        except OSError as exc:
            failure = str(exc)
        finally:
            await terminate_process(proc)
        LOG.warning(
            "AI Port on-demand snapshot for %s failed (%s)",
            cam.device_id, redact_stream_urls(failure, stream_url=source_url),
        )
        return None

    async def _upload_snapshot(self, uri: str, jpeg_bytes: bytes, filename: str) -> None:
        assert self._upload_session is not None
        parsed = urlsplit(uri)
        if parsed.hostname and parsed.hostname.lower() != self.config.controller.host.lower():
            raise ValueError(f"Refusing non-controller upload host: {parsed.hostname}")
        form = aiohttp.FormData()
        form.add_field("payload", jpeg_bytes, filename=filename, content_type="image/jpeg")
        async with self._upload_session.post(uri, data=form, allow_redirects=False) as resp:
            if not 200 <= resp.status < 300:
                text = (await resp.text())[:200]
                raise RuntimeError(f"Snapshot upload HTTP {resp.status}: {text}")
        LOG.debug("Uploaded snapshot %s (%d bytes) -> %s", filename, len(jpeg_bytes), parsed.path)

    def _ensure_analyzer(self, cam: PairedCameraState) -> None:
        if cam.tracker is None:
            cam.tracker = SmartDetectTracker(
                device_id=cam.device_id,
                snapshots=self.snapshots,
                allowed_types=self._tracker_types(cam),
                zones=list(cam.zones) if cam.zones is not None else None,
                exclude_zones=list(cam.exclude_zones),
                lines=list(cam.lines),
                loiter_zones=list(cam.loiter_zones),
                leave_grace_ms=int(self.config.aiport.leave_grace_seconds * 1000),
                stationary_timeout_ms=int(self.config.aiport.stationary_timeout_seconds * 1000),
                reentry_ms=int(self.config.aiport.reentry_seconds * 1000),
                frame_aspect=cam.width / cam.height,
            )
        if cam.analyzer_task is None or cam.analyzer_task.done():
            cam.analyzer_task = asyncio.create_task(
                self._analyze_camera_loop(cam),
                name=f"keystone-detect-{cam.device_id}",
            )

    async def _handle_change_audio_events_settings(self, payload: dict[str, Any]) -> dict[str, Any]:
        dev_id = str(payload.get("deviceID") or "").strip().upper()
        cam = self._cameras.get(dev_id) if dev_id else None
        if cam is None:
            LOG.debug("ChangeAudioEventsSettings for unknown camera %r", dev_id)
            return payload
        new_enabled = parse_audio_events_settings(payload)
        prev_enabled = set(cam.enabled_audio_types)
        if new_enabled != prev_enabled:
            LOG.info(
                "Protect audio detection settings updated for %s: %s",
                dev_id,
                ", ".join(sorted(new_enabled)) if new_enabled else "none",
            )
        cam.enabled_audio_types = new_enabled
        cam.audio_speak_enabled = SPEAK_TYPE in new_enabled
        removed = prev_enabled - new_enabled
        if removed and cam.audio_tracker is not None:
            leave = cam.audio_tracker.flush_leave(*self._audio_clocks(cam), alarm_types=removed)
            if leave is not None:
                await self._emit_audio_event(cam, leave)
        await self._sync_audio_vad(cam)
        return payload

    def _camera_active(self, cam: PairedCameraState) -> bool:
        """True while this exact pairing is still the active camera for its device ID."""
        return self._cameras.get(cam.device_id) is cam

    def _effective_audio_types(self, cam: PairedCameraState) -> set[str]:
        """Protect-enabled audio types that are also enabled in Keystone config."""
        if not cam.audio or not self._camera_active(cam):
            return set()
        allowed = set(self.supported_audio_types)
        return cam.enabled_audio_types & allowed

    def _audio_vad_wanted(self, cam: PairedCameraState) -> bool:
        return bool(self._effective_audio_types(cam))

    def _new_audio_tracker(self, cam: PairedCameraState) -> AudioEventTracker:
        ap = self.config.aiport
        tracker = AudioEventTracker(
            cam.device_id,
            speak_threshold=ap.audio_vad_threshold,
            speak_min_speech_ms=ap.audio_vad_min_speech_ms,
            speak_hangover_ms=ap.audio_vad_hangover_ms,
            speak_max_event_seconds=ap.audio_vad_max_event_seconds,
            speak_min_dbfs=ap.audio_vad_min_dbfs,
            alarm_threshold=ap.audio_alarms_threshold,
            alarm_hop_ms=ap.audio_alarms_hop_ms,
            alarm_hangover_ms=ap.audio_alarms_hangover_ms,
            alarm_cooldown_ms=ap.audio_alarms_cooldown_ms,
            alarm_max_event_seconds=ap.audio_alarms_max_event_seconds,
            alarm_min_dbfs=ap.audio_alarms_min_dbfs,
        )
        # A replacement pairing must not reuse event IDs that an older pairing for the
        # same device may still emit a final "leave" for.
        base = self._audio_event_seq.get(cam.device_id, 0)
        for retiring in self._retiring_cameras.values():
            if retiring.device_id == cam.device_id and retiring.audio_tracker is not None:
                base = max(base, retiring.audio_tracker.event_id)
        tracker.event_id = base
        return tracker

    async def _sync_audio_vad(self, cam: PairedCameraState) -> None:
        """Start or stop the camera's audio detection loop to match config, SDP audio and Protect."""
        if self._audio_vad_wanted(cam):
            if cam.audio_vad_task is None or cam.audio_vad_task.done():
                if cam.audio_tracker is None:
                    cam.audio_tracker = self._new_audio_tracker(cam)
                cam.audio_vad_task = asyncio.create_task(
                    self._audio_vad_camera_loop(cam), name=f"keystone-audio-{cam.device_id}"
                )
        else:
            await self._stop_audio_vad(cam)

    async def _stop_audio_vad(self, cam: PairedCameraState) -> None:
        task = cam.audio_vad_task
        cam.audio_vad_task = None
        if task is not None and not task.done():
            task.cancel()
            await join_cancelled_task(task)
        await self._flush_audio_leave(cam)

    def _camera_clocks(self, cam: PairedCameraState, now_mono: float) -> tuple[int, int]:
        if cam.relay is not None and not getattr(cam.relay, "avc_incompatible", False):
            return cam.relay.current_clocks()
        wall_ms = int(time.time() * 1000) + self._clock_offset_ms
        stream_ms = int((now_mono - self._started_at) * 1000)
        return wall_ms, stream_ms

    def _audio_clocks(self, cam: PairedCameraState) -> tuple[int, int, int]:
        now_mono = time.monotonic()
        wall_ms, stream_ms = self._camera_clocks(cam, now_mono)
        return wall_ms, stream_ms, int(now_mono * 1000)

    async def _emit_audio_event(
        self,
        cam: PairedCameraState,
        payload: dict[str, Any],
        *,
        detail: str = "",
        alarm_scores: dict[str, float] | None = None,
    ) -> None:
        if not await self._send_msg("EventSmartAudio", payload):
            return
        event_id = payload.get("eventId")
        if isinstance(event_id, int):
            self._audio_event_seq[cam.device_id] = max(
                self._audio_event_seq.get(cam.device_id, 0), event_id
            )
        activities = []
        cam.audio_events_emitted += 1
        self.total_audio_events += 1
        transitions: list[str] = []
        entered: list[str] = []
        for audio_type in ALL_PROTECT_AUDIO_TYPES:
            state = payload.get(audio_type)
            if state == "enter":
                entered.append(audio_type)
                cam.audio_events_by_type[audio_type] = cam.audio_events_by_type.get(audio_type, 0) + 1
                self.total_audio_events_by_type[audio_type] = (
                    self.total_audio_events_by_type.get(audio_type, 0) + 1
                )
            if state in {"enter", "leave"}:
                transitions.append(f"{audio_type}={state}")
        if transitions:
            score_parts = [
                f"{audio_type}={alarm_scores[audio_type]:.2f}"
                for audio_type in entered
                if alarm_scores and audio_type in alarm_scores
            ]
            diag_parts = [p for p in (" ".join(score_parts), detail if entered else "") if p]
            diag_suffix = f" ({' '.join(diag_parts)})" if diag_parts else ""
            LOG.info(
                "AI Port EventSmartAudio %s cam=%s eventId=%s level=%.1fdB%s",
                " ".join(transitions),
                cam.device_id,
                payload.get("eventId"),
                payload.get("leveldB", 0.0),
                diag_suffix,
            )
            if entered:
                cam_name = self._camera_name(cam.device_id) or cam.device_id
                level_db = payload.get("leveldB")
                level_suffix = (
                    f" ({level_db:.1f} dB)" if isinstance(level_db, (int, float)) else ""
                )
                for audio_type in entered:
                    desc = (
                        f"Speech detected via Silero VAD{level_suffix}"
                        if audio_type == "alrmSpeak"
                        else f"Smart audio {audio_type} detected via YAMNet{level_suffix}"
                    )
                    item = append_activity(
                        self.recent_activity,
                        {
                            "kind": "audio",
                            "source": "aiport",
                            "cameraId": cam.device_id,
                            "cameraName": cam_name,
                            "eventId": str(payload.get("eventId") or ""),
                            "audioType": audio_type,
                            "leveldB": round(float(level_db), 1)
                            if isinstance(level_db, (int, float))
                            else None,
                            "description": desc,
                        },
                    )
                    activities.append(dict(item))
        if self.history is not None:
            await self.history.record_async(*activities, emitted_by=cam.device_id)

    async def _flush_audio_leave(self, cam: PairedCameraState) -> None:
        tracker = cam.audio_tracker
        if tracker is None:
            return
        payload = tracker.flush_leave(*self._audio_clocks(cam))
        if payload is not None:
            await self._emit_audio_event(cam, payload)

    async def _audio_vad_camera_loop(self, cam: PairedCameraState) -> None:
        """Decode one 16 kHz mono PCM stream per camera; feed Silero VAD + YAMNet lazily."""
        backoff = 2.0
        silent_strikes = 0
        vad_prepared = False
        yamnet_prepared = False
        vad_retry_mono = 0.0
        yamnet_retry_mono = 0.0
        if cam.audio_tracker is None:
            cam.audio_tracker = self._new_audio_tracker(cam)
        tracker = cam.audio_tracker

        async def _ensure_yamnet(purpose: str) -> bool:
            nonlocal yamnet_prepared, yamnet_retry_mono
            if yamnet_prepared:
                return True
            if time.monotonic() < yamnet_retry_mono:
                return False
            try:
                await self.audio_classifier.prepare()
                yamnet_prepared = True
                return True
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                yamnet_retry_mono = time.monotonic() + 60.0
                LOG.warning("YAMNet classifier unavailable (%s); %s retries in 60s", exc, purpose)
                return False

        async def _ensure_models(effective: set[str]) -> tuple[bool, bool]:
            nonlocal vad_prepared, vad_retry_mono
            want_speak = SPEAK_TYPE in effective
            want_yamnet = bool(effective - {SPEAK_TYPE})

            if want_speak and not vad_prepared and time.monotonic() >= vad_retry_mono:
                try:
                    await self.audio_vad.prepare()
                    vad_prepared = True
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    vad_retry_mono = time.monotonic() + 60.0
                    LOG.warning("Silero VAD unavailable (%s); speech detection retries in 60s", exc)

            yamnet_ready = await _ensure_yamnet("audio alarms") if want_yamnet else False
            return (want_speak and vad_prepared), yamnet_ready

        async def _verify_speech_candidate(
            window: Any, *, frame_wall: int, frame_stream: int, frame_mono: int
        ) -> bool:
            """Verify a deferred Silero speech candidate via YAMNet; returns False if camera retired."""
            nonlocal yamnet_prepared, yamnet_retry_mono
            threshold = self.config.aiport.audio_vad_yamnet_threshold
            verify_ok = True
            verify_score: float | None = None
            verify_diag = ""
            if await _ensure_yamnet("speech verification"):
                if not self._camera_active(cam):
                    return False
                try:
                    verify_ok, verify_score, verify_diag = (
                        await self.audio_classifier.verify_speech(window, threshold=threshold)
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    yamnet_prepared = False
                    yamnet_retry_mono = time.monotonic() + 60.0
                    LOG.warning(
                        "YAMNet speech verification failed (%s); failing open and retrying in 60s",
                        exc,
                    )
            if not self._camera_active(cam):
                return False
            if SPEAK_TYPE not in self._effective_audio_types(cam):
                tracker.reject_speech_enter()
                return True
            if verify_ok:
                payload = tracker.confirm_speech_enter(
                    wall_ms=frame_wall, stream_ms=frame_stream, mono_ms=frame_mono
                )
                if payload is not None:
                    scores_arg = {SPEAK_TYPE: verify_score} if verify_score is not None else None
                    await self._emit_audio_event(
                        cam, payload, detail=verify_diag, alarm_scores=scores_arg
                    )
            else:
                tracker.reject_speech_enter()
                LOG.debug(
                    "AI Port rejected alrmSpeak candidate cam=%s (yamnet=%.2f < %.2f %s)",
                    cam.device_id,
                    verify_score or 0.0,
                    threshold,
                    verify_diag,
                )
            return True

        while self._audio_vad_wanted(cam):
            run_speak, run_yamnet = await _ensure_models(self._effective_audio_types(cam))
            if not self._camera_active(cam):
                return
            if not run_speak and not run_yamnet:
                await asyncio.sleep(60.0)
                continue

            proc: asyncio.subprocess.Process | None = None
            relay = self._local_flv_relay(cam)
            if relay is not None and not relay.audio_active:
                relay = None
            local = relay.subscribe_local(video=False, audio=True) if relay is not None else None
            feeder = None
            got_audio = False
            try:
                input_args = (
                    _LOCAL_FLV_INPUT if local is not None
                    else ["-rtsp_transport", "tcp", "-i", cam.stream_url]
                )
                args = [
                    self.config.ffmpeg_path,
                    "-nostdin",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    *input_args,
                    "-vn",
                    "-ac",
                    "1",
                    "-ar",
                    str(SAMPLE_RATE),
                    "-f",
                    "s16le",
                    "pipe:1",
                ]
                proc = await asyncio.create_subprocess_exec(
                    *args,
                    stdin=asyncio.subprocess.PIPE if local is not None else None,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                if local is not None:
                    assert proc.stdin is not None
                    feeder = asyncio.create_task(local.feed(proc.stdin))
                assert proc.stdout is not None
                vad_stream = SileroVadStreamState()
                speech_ring = TrailingAudioBuffer()
                hop_samples = int(round(SAMPLE_RATE * self.config.aiport.audio_alarms_hop_ms / 1000.0))
                yamnet_stream = YamnetStreamState(hop_samples=hop_samples)

                while self._audio_vad_wanted(cam):
                    timeout = AUDIO_VAD_READ_TIMEOUT if got_audio else AUDIO_VAD_FIRST_READ_TIMEOUT
                    try:
                        chunk = await asyncio.wait_for(
                            proc.stdout.readexactly(AUDIO_VAD_BATCH_BYTES), timeout=timeout
                        )
                        eof = False
                    except asyncio.IncompleteReadError as exc:
                        chunk, eof = exc.partial, True
                    except TimeoutError:
                        if not got_audio:
                            break  # silent mic: handled below with a long backoff
                        raise
                    if chunk:
                        if not got_audio:
                            got_audio = True
                            silent_strikes = 0
                            backoff = 2.0
                            LOG.info("AI Port smart audio receiving audio for %s", cam.device_id)

                        effective = self._effective_audio_types(cam)
                        run_speak, run_yamnet = await _ensure_models(effective)
                        if not run_speak and not run_yamnet:
                            break

                        samples = pcm_s16le_to_float32(chunk)
                        wall_ms, stream_ms, mono_ms = self._audio_clocks(cam)

                        if run_speak:
                            ap_cfg = self.config.aiport
                            verify_enabled = bool(
                                ap_cfg.audio_vad_yamnet_verify and ap_cfg.audio_alarms_enabled
                            )
                            if verify_enabled:
                                speech_ring.append(samples)
                            else:
                                speech_ring.reset()
                            probs, rms = await self.audio_vad.process(vad_stream, samples)
                            if not self._camera_active(cam):
                                return
                            n = len(probs)
                            pending_samples = len(vad_stream.pending)
                            batch_now = time.monotonic()
                            for i in range(n):
                                if not self._camera_active(cam):
                                    return
                                if SPEAK_TYPE not in self._effective_audio_types(cam):
                                    vad_stream.reset()
                                    speech_ring.reset()
                                    break
                                back = (n - 1 - i) * FRAME_MS
                                frame_wall = wall_ms - back
                                frame_stream = stream_ms - back
                                frame_mono = mono_ms - back
                                defer_enter = verify_enabled and (
                                    yamnet_prepared or batch_now >= yamnet_retry_mono
                                )
                                for payload in tracker.update_speech(
                                    float(probs[i]),
                                    float(rms[i]),
                                    wall_ms=frame_wall,
                                    stream_ms=frame_stream,
                                    mono_ms=frame_mono,
                                    defer_enter=defer_enter,
                                ):
                                    await self._emit_audio_event(cam, payload)
                                if tracker.speech_candidate_ready:
                                    trailing_samples = (
                                        (n - 1 - i) * WINDOW_SAMPLES + pending_samples
                                    )
                                    window = speech_ring.window_ending_before(trailing_samples)
                                    if not await _verify_speech_candidate(
                                        window,
                                        frame_wall=frame_wall,
                                        frame_stream=frame_stream,
                                        frame_mono=frame_mono,
                                    ):
                                        return
                            if verify_enabled:
                                speech_ring.trim()
                        else:
                            vad_stream.reset()
                            speech_ring.reset()

                        yamnet_types = effective - {SPEAK_TYPE}
                        if run_yamnet and yamnet_types:
                            results = await self.audio_classifier.process(yamnet_stream, samples)
                            if not self._camera_active(cam):
                                return
                            diags = yamnet_stream.last_diagnostics
                            for idx, (alarm_scores, win_rms, trailing_ms) in enumerate(results):
                                if not self._camera_active(cam):
                                    return
                                filtered = {
                                    k: alarm_scores[k] for k in yamnet_types if k in alarm_scores
                                }
                                diag = diags[idx] if idx < len(diags) else ""
                                for payload in tracker.update_alarms(
                                    filtered,
                                    win_rms,
                                    wall_ms=wall_ms - trailing_ms,
                                    stream_ms=stream_ms - trailing_ms,
                                    mono_ms=mono_ms - trailing_ms,
                                    hop_ms=self.config.aiport.audio_alarms_hop_ms,
                                ):
                                    await self._emit_audio_event(
                                        cam, payload, detail=diag, alarm_scores=filtered
                                    )
                        else:
                            yamnet_stream.reset()
                    if eof:
                        break
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                LOG.warning(
                    "AI Port smart audio for %s interrupted (%s); retrying in %.0fs",
                    cam.device_id,
                    redact_credentials(str(exc)),
                    backoff,
                )
            finally:
                if local is not None:
                    local.close()
                await terminate_process(proc)
                if feeder is not None:
                    await feeder
                with contextlib.suppress(Exception):
                    await self._flush_audio_leave(cam)

            if not self._audio_vad_wanted(cam):
                break
            if local is not None and relay is not None and relay.avc_incompatible:
                continue
            if got_audio:
                delay = backoff
                backoff = min(15.0, backoff * 2)
            else:
                delay = AUDIO_VAD_SILENT_BACKOFFS[min(silent_strikes, len(AUDIO_VAD_SILENT_BACKOFFS) - 1)]
                level = logging.INFO if silent_strikes == 0 else logging.DEBUG
                LOG.log(
                    level,
                    "AI Port smart audio: no audio from %s (muted mic?); retrying in %.0fs",
                    cam.device_id,
                    delay,
                )
                silent_strikes += 1
            await asyncio.sleep(delay)

    async def _stop_camera_pipelines(self, cam: PairedCameraState) -> None:
        cam.stopping_pipelines = True
        async with cam.analysis_switch_lock:
            cam.analysis_generation += 1
        operation_tasks = {
            task
            for operation_id, task in self._analysis_profile_operation_tasks.items()
            if self._analysis_profile_operations.get(operation_id, {}).get("deviceId") == cam.device_id
            and not task.done()
        }
        pending_tasks = {
            task
            for task in (
                cam.profile_refresh_task,
                cam.profile_auto_refresh_task,
                cam.analysis_restore_task,
            ) + tuple(operation_tasks)
            if task is not None and task is not asyncio.current_task() and not task.done()
        }
        for pending_task in pending_tasks:
            pending_task.cancel()
        for pending_task in pending_tasks:
            await join_cancelled_task(pending_task)
        cam.profile_refresh_task = None
        cam.profile_auto_refresh_task = None
        cam.analysis_restore_task = None
        await self._stop_audio_vad(cam)
        task = cam.analyzer_task
        cam.analyzer_task = None
        if task is not None:
            task.cancel()
            await join_cancelled_task(task)
        snapshots = tuple(cam.snapshot_tasks)
        for snapshot in snapshots:
            snapshot.cancel()
        await asyncio.gather(*snapshots, return_exceptions=True)
        sub_task = cam.substream_task
        cam.substream_task = None
        if sub_task is not None:
            sub_task.cancel()
            await join_cancelled_task(sub_task)
        fb_task = cam.substream_fallback_task
        cam.substream_fallback_task = None
        if fb_task is not None:
            fb_task.cancel()
            await join_cancelled_task(fb_task)
        await self._stop_substream_relay(cam)
        analysis_relays = {
            id(relay): relay
            for relay in (
                cam.analysis_relay,
                cam.analysis_candidate_relay,
                cam.analysis_fallback_relay,
            )
            if relay is not None
        }
        for relay in analysis_relays.values():
            await relay.stop()
        cam.analysis_relay = None
        cam.analysis_candidate_relay = None
        cam.analysis_fallback_relay = None
        if cam.relay is not None:
            await cam.relay.stop()
            cam.relay = None

    async def _maybe_scan_faces(
        self,
        cam: PairedCameraState,
        dets: list[Any],
        frame: bytes,
        now_mono: float,
        *,
        defer_commit: bool = False,
    ) -> list[DetectedFace] | None:
        """Throttled native face extraction while a person is visible (shared FaceRecognizer)."""
        recognizer = self.face_recognizer
        if (
            recognizer is None
            or not self.native_faces_enabled
            or not recognizer.ready
            or "face" not in cam.enabled_types
            or cam.tracker is None
        ):
            return None
        regions = person_face_regions(dets)
        if not regions:
            return None
        if now_mono - cam.last_face_scan < FACE_SCAN_INTERVAL_S:
            return None
        if not cam.tracker.needs_face_scan():
            return None  # every visible person already has a sharp frontal face this event
        cam.last_face_scan = now_mono
        try:
            async with self._reader_operation(cam, "face"):
                faces = await asyncio.to_thread(recognizer.detect_faces_in_frame, frame, regions)
        except Exception as exc:
            LOG.debug("AI Port face scan failed for %s: %s", cam.device_id, exc)
            return None
        if faces and not defer_commit:
            await self._record_face_detections(cam, faces)
        return faces

    async def _record_face_detections(
        self, cam: PairedCameraState, faces: list[DetectedFace]
    ) -> None:
        if not faces:
            return
        cam.faces_detected += len(faces)
        self.total_faces += len(faces)
        cam_name = self._camera_name(cam.device_id) or cam.device_id
        matched_ids = [
            {"name": f.match.name, "source": "face", "similarity": round(f.match.similarity, 4)}
            for f in faces
            if f.match is not None
        ]
        try:
            thumb_bytes = faces[0].crop_jpeg(max_side=128)
        except Exception:
            thumb_bytes = None
        names = ", ".join(m["name"] for m in matched_ids)
        desc = (
            f"AI Port face matched: {names}"
            if names
            else f"AI Port detected {len(faces)} quality face(s) for Protect"
        )
        await self._record_activity(
            {
                "kind": "face",
                "source": "aiport",
                "cameraId": cam.device_id,
                "cameraName": cam_name,
                "identities": matched_ids,
                "faces": {
                    "framesScanned": 1,
                    "detections": len(faces),
                    "qualityFaces": len(faces),
                    "matches": [f.match.to_dict() for f in faces if f.match is not None],
                },
                "description": desc,
            },
            thumb_jpeg=thumb_bytes,
        )

    def _lpr_ready_for(self, cam: PairedCameraState) -> bool:
        return bool(
            self._effective_lpr_provider(cam) == "native"
            and self.native_lpr_provider is not None
            and self.native_lpr_provider.ready
            and "licensePlate" in cam.enabled_types
            and cam.tracker is not None
        )

    async def _run_lpr(
        self,
        cam: PairedCameraState,
        frame: bytes,
        wall_ms: int,
        *,
        result_is_valid: Callable[[], bool] | None = None,
    ) -> None:
        """Read plates on this frame's moving vehicle tracks that have no locked plate yet."""
        assert self.lpr is not None and cam.tracker is not None
        candidates = cam.tracker.lpr_candidates(wall_ms, lock_conf=LPR_LOCK_CONFIDENCE)
        if not candidates:
            return
        plates = await self._scan_plates(cam, frame, wall_ms, candidates)
        if result_is_valid is not None and not result_is_valid():
            return
        for tid, _box in candidates:
            cam.tracker.note_lpr_attempt(tid)
        active_tids = {tid for tid, _box in candidates}
        for stale_tid in [tid for tid in cam.plate_votes if tid not in active_tids]:
            cam.plate_votes.pop(stale_tid, None)
        for plate in plates:
            tid = plate.vehicle_tracker_id
            if tid is None:
                continue
            voter = cam.plate_votes.get(tid)
            if voter is None:
                formats = getattr(self.lpr, "plate_formats", None)
                voter = cam.plate_votes[tid] = PlateVoteTracker(formats=formats)
            voter.add(plate)
            chosen = voter.consensus() or plate
            if cam.tracker.set_plate(tid, chosen.text, chosen.confidence, chosen.candidates):
                await self._record_plate(cam, chosen)

    async def _scan_plates(
        self, cam: PairedCameraState, frame: bytes, wall_ms: int,
        candidates: list[tuple[int, tuple[float, float, float, float]]],
    ) -> list[PlateDetection]:
        provider = self.native_lpr_provider
        if provider is None or self._effective_lpr_provider(cam) != "native":
            return []
        cam.lpr_last_mono = time.monotonic()
        infer_started = time.monotonic()
        try:
            profile_identity = (
                cam.analysis_profile_token
                if cam.analysis_mode == "profile" and cam.analysis_profile_token
                else "follow_protect_paired"
            )
            async with self._reader_operation(cam, "lpr"):
                observations = await provider.observe(
                    frame,
                    camera_id=cam.device_id,
                    profile_identity=profile_identity,
                    timestamp_ms=wall_ms,
                    vehicle_regions=[box for _, box in candidates] or None,
                    vehicle_tracker_ids=[tid for tid, _ in candidates] or None,
                )
            plates = [
                observation.native_detection
                for observation in observations
                if observation.native_detection is not None
            ]
        except Exception as exc:
            cam.lpr_inference_failures += 1
            cam.lpr_inference_last_ms = round((time.monotonic() - infer_started) * 1000, 2)
            if self.lpr is not None:
                self.lpr.last_error = f"{type(exc).__name__}: {exc}"
            LOG.debug("AI Port LPR failed for %s: %s", cam.device_id, exc)
            return []
        infer_finished = time.monotonic()
        cam.lpr_inference_runs += 1
        cam.lpr_inference_last_ms = round((infer_finished - infer_started) * 1000, 2)
        cam.lpr_inference_times.append((infer_finished, cam.lpr_inference_last_ms))
        return plates

    async def _record_activity(self, entry: dict[str, Any], *, thumb_jpeg: bytes | None = None) -> None:
        item = append_activity(self.recent_activity, entry, thumb_jpeg=thumb_jpeg)
        if self.history is not None:
            await self.history.record_async(dict(item))

    async def _record_plate(self, cam: PairedCameraState, plate: PlateDetection) -> None:
        cam.plates_recognized += 1
        self.total_plates += 1
        cam_name = self._camera_name(cam.device_id) or cam.device_id
        vehicle_label = self.config.vehicles.get(plate.text) or plate.text
        await self._record_activity(
            {
                "kind": "lpr",
                "source": "aiport",
                "cameraId": cam.device_id,
                "cameraName": cam_name,
                "identities": [
                    {
                        "name": vehicle_label,
                        "source": "lpr",
                        "kind": "vehicle",
                        "plate": plate.text,
                        "similarity": round(plate.confidence, 4),
                    }
                ],
                "plates": {"plates": [plate.to_dict()]},
                "description": f"AI Port read plate {plate.text} ({round(plate.confidence * 100)}%)",
            },
            thumb_jpeg=plate.crop_jpeg or None,
        )
        LOG.info(
            "AI Port LPR cam=%s vehicle=%s plate=%s conf=%.2f",
            cam.device_id,
            plate.vehicle_tracker_id,
            plate.text,
            plate.confidence,
        )

    async def _analyzer_hwaccel(self, cam: PairedCameraState) -> tuple[str | None, str | None]:
        accel = self.config.acceleration
        if not accel.enabled or cam.hwaccel_disabled:
            return None, None
        return await asyncio.to_thread(
            probe_video_decode, self.config.ffmpeg_path, accel.ffmpeg_hwaccel, accel.ffmpeg_device
        )

    def _package_enabled_for(self, cam: PairedCameraState) -> bool:
        return bool(
            self._effective_package_enabled(cam)
            and "package" in cam.enabled_types
            and cam.tracker is not None
        )

    def _get_package_state(self, cam: PairedCameraState) -> PackageCameraState:
        if cam.package_state is None:
            cam.package_state = PackageCameraState(
                scan_interval_seconds=self.config.aiport.package_scan_interval_seconds,
            )
        return cam.package_state

    def _package_followup_due(self, cam: PairedCameraState, now_mono: float) -> bool:
        if not self._package_enabled_for(cam) or cam.package_state is None:
            return False
        return cam.package_state.followup_due(now_mono)

    def _update_package_person_state(
        self, cam: PairedCameraState, dets: list[Any], now_mono: float
    ) -> None:
        if not self._package_enabled_for(cam):
            return
        person_active = any(d.object_type == "person" for d in dets) or (
            cam.tracker is not None and cam.tracker.has_active_person()
        )
        self._get_package_state(cam).note_person_state(person_active, now_mono)

    async def _maybe_scan_packages(
        self,
        cam: PairedCameraState,
        dets: list[Any],
        frame: bytes,
        now_mono: float,
        *,
        has_motion: bool = True,
        defer_commit: bool = False,
    ) -> list[Any]:
        """Run the throttled lazy package scan, optionally deferring result side effects."""
        if not self._package_enabled_for(cam):
            return []
        if now_mono < self._package_retry_after:
            return []
        assert cam.tracker is not None
        pkg_state = self._get_package_state(cam)
        has_person_or_vehicle = any(d.object_type in {"person", "vehicle"} for d in dets)
        if not pkg_state.should_scan(
            now_mono,
            has_motion=has_motion,
            has_person_or_vehicle=has_person_or_vehicle,
        ):
            return []

        pkg_state.mark_scanned(now_mono)
        infer_started = time.monotonic()
        cam.package_inference_attempts += 1
        try:
            async with self._reader_operation(cam, "package"):
                verified = await self.package_detector.detect(
                    frame, filter_fn=cam.tracker.matches_zone
                )
        except Exception as exc:
            infer_finished = time.monotonic()
            cam.package_inference_last_ms = round((infer_finished - infer_started) * 1000, 2)
            cam.package_inference_times.append((infer_finished, cam.package_inference_last_ms))
            cam.package_inference_failures += 1
            if not self.package_detector.ready:
                self._package_retry_after = now_mono + 60.0
                LOG.warning(
                    "AI Port package detector unavailable (%s); retrying in 60s", exc
                )
            else:
                LOG.debug("AI Port package scan failed for %s: %s", cam.device_id, exc)
            return []
        infer_finished = time.monotonic()
        cam.package_inference_runs += 1
        cam.package_inference_last_ms = round((infer_finished - infer_started) * 1000, 2)
        cam.package_inference_times.append((infer_finished, cam.package_inference_last_ms))

        if defer_commit:
            return verified
        arrivals = self._commit_package_arrivals(cam, verified, now_mono)
        await self._record_package_arrivals(cam, arrivals)
        return arrivals

    def _commit_package_arrivals(
        self, cam: PairedCameraState, detections: list[Any], now_mono: float
    ) -> list[Any]:
        """Apply package suppression and counters only after the analyzer accepts the frame."""
        arrivals = self._get_package_state(cam).filter_arrivals(detections, now_mono)
        if arrivals:
            cam.packages_detected += len(arrivals)
            self.total_packages += len(arrivals)
        return arrivals

    async def _record_package_arrivals(
        self, cam: PairedCameraState, arrivals: list[Any]
    ) -> None:
        if arrivals:
            best_conf = max(d.confidence for d in arrivals)
            cam_name = self._camera_name(cam.device_id) or cam.device_id
            await self._record_activity(
                {
                    "kind": "package",
                    "source": "aiport",
                    "cameraId": cam.device_id,
                    "cameraName": cam_name,
                    "count": len(arrivals),
                    "confidence": round(best_conf, 3),
                    "description": (
                        f"D-FINE detected {len(arrivals)} package(s) ({round(best_conf * 100)}%)"
                    ),
                },
            )
            LOG.info(
                "AI Port package arrival cam=%s count=%d bestConf=%.2f",
                cam.device_id,
                len(arrivals),
                best_conf,
            )

    async def _emit_smart_event(self, cam: PairedCameraState, payload: dict[str, Any]) -> None:
        if not await self._send_msg("EventSmartDetect", payload):
            return
        cam.events_emitted += 1
        self.total_smart_events += 1
        activities = []
        edge = payload.get("edgeType")
        if edge in {"enter", "leave"}:
            types = sorted({d["objectType"] for d in payload.get("descriptors") or []})
            if edge == "enter":
                cam.basic_sent_enter_counts.update(set(types) & {"person", "vehicle", "animal"})
            LOG.info(
                "AI Port EventSmartDetect %s cam=%s objects=%s snaps=%d",
                edge, cam.device_id, types, len(payload.get("smartDetectSnapshots") or []),
            )
            # The package detector already records its own arrival activity with confidence.
            detected = [t for t in types if t != "package"]
            if edge == "enter" and detected:
                item = append_activity(self.recent_activity, {
                    "kind": "detection",
                    "source": "aiport",
                    "cameraId": cam.device_id,
                    "cameraName": self._camera_name(cam.device_id) or cam.device_id,
                    "tags": detected,
                    "description": f"Detected {', '.join(detected)}",
                })
                activities.append(dict(item))
        if self.history is not None:
            await self.history.record_async(*activities, emitted_by=cam.device_id)

    @contextlib.contextmanager
    def _live_detection(self) -> Iterator[None]:
        self._active_detections += 1
        self._detection_idle.clear()
        try:
            yield
        finally:
            self._active_detections -= 1
            if self._active_detections == 0:
                self._detection_idle.set()

    @contextlib.asynccontextmanager
    async def _reader_operation(self, cam: PairedCameraState, operation: str) -> AsyncIterator[None]:
        """Expose an in-flight frame consumer operation without changing its scheduling."""
        process = cam.analysis_reader_process
        active = process is not None and process.returncode is None
        if active:
            cam.analysis_consumer_stage = "inference"
            cam.analysis_consumer_stage_started_mono = time.monotonic()
            cam.analysis_reader_current_operation = operation
        try:
            yield
        finally:
            if active and cam.analysis_reader_process is process:
                cam.analysis_reader_current_operation = None
                cam.analysis_consumer_stage = "processing_frame"
                cam.analysis_consumer_stage_started_mono = time.monotonic()

    async def wait_for_detection_idle(self) -> None:
        while self._active_detections:
            await self._detection_idle.wait()

    async def _detect_objects(
        self, cam: PairedCameraState, frame: bytes, now_mono: float, animal_decisions: list[AnimalDecision],
    ) -> list[Detection]:
        started = time.monotonic()
        try:
            async with self._reader_operation(cam, "yolox"):
                detections = await self._basic_inference_gate.run(
                    cam.device_id, lambda: self.detector.detect(frame),
                )
        except Exception:
            cam.analysis_inference_failures += 1
            raise
        finished = time.monotonic()
        cam.analysis_inference_runs += 1
        cam.analysis_inference_last_ms = round((finished - started) * 1000, 2)
        cam.analysis_inference_times.append((finished, cam.analysis_inference_last_ms))
        if "animal" in cam.enabled_types and cam.tracker is not None:
            return await self.animal_verifier.filter(
                frame, detections, animal_decisions, now_mono, filter_fn=cam.tracker.tracks_detection,
            )
        return detections

    async def _analyze_camera_loop(self, cam: PairedCameraState) -> None:
        """Sample low-FPS frames from RTSP, motion-gate YOLOX, and emit EventSmartDetect."""
        task_generation = cam.analysis_generation
        cam.analysis_reader_analysis_generation = task_generation
        backoff = 1.0
        motion_gate = MotionGate(threshold=self.config.aiport.motion_threshold)
        zero_frame_failures = 0
        baseline_seeded = False
        # A late verification must only update the cache of the stream that submitted it.
        animal_decisions: list[AnimalDecision] = []
        videotoolbox_format = "nv12"
        retrying_videotoolbox_format = False
        assert cam.tracker is not None
        use_camera_clock = self._uses_camera_clock(cam)
        camera_clock_retry_at = 0.0
        camera_clock_backoff = 1.0
        read_clock_epoch = object()
        read_clock_offset_ms = None
        detect_fps = self._effective_analysis_fps(cam)
        analyze_width = self._effective_analysis_width(cam)
        snapshot_width = self._effective_snapshot_width(cam)
        if snapshot_width <= analyze_width:
            snapshot_width = 0

        while self._cameras.get(cam.device_id) is cam:
            if cam.analysis_blocked:
                cam.analysis_status = "failed" if cam.analysis_failure else "revalidating"
                await asyncio.sleep(0.5)
                continue
            cam.analysis_status = "starting"
            proc: asyncio.subprocess.Process | None = None
            snapshot_frames: AnalyzerSnapshotFrames | None = None
            hwaccel, vaapi_device = await self._analyzer_hwaccel(cam)
            route = self._resolve_media_route(cam)
            analysis_url = route.analysis_url
            selected_profile = next(
                (
                    item for item in cam.profile_catalog
                    if cam.analysis_mode == "profile"
                    and item.profile.token == cam.analysis_profile_token
                ),
                None,
            )
            if cam.analysis_mode == "profile":
                try:
                    if route.wait_reason or selected_profile is None:
                        raise ProfileMediaSecurityError("analysis_profile_not_revalidated")
                    validate_profile_rtsp_url(analysis_url)
                    verify_profile_media_tools(
                        self.config.ffmpeg_path,
                        ffprobe_path=resolve_ffprobe(self.config.ffmpeg_path),
                    )
                except ProfileMediaSecurityError:
                    cam.analysis_status = "failed"
                    cam.analysis_failure = "analysis_profile_media_security_failed"
                    cam.analysis_blocked = True
                    await asyncio.sleep(0.5)
                    continue
            relay = self._local_analysis_flv_relay(cam)
            local = relay.subscribe_local() if relay is not None else None
            source_width = (
                ((selected_profile.observed or {}).get("width") if selected_profile else None)
                or (selected_profile.profile.width if selected_profile else cam.width)
            )
            source_height = (
                ((selected_profile.observed or {}).get("height") if selected_profile else None)
                or (selected_profile.profile.height if selected_profile else cam.height)
            )
            observed_source = (
                selected_profile.observed if selected_profile and not selected_profile.matches_paired_stream
                else getattr(cam.relay, "input_observed", None)
            )
            # A wider cap cannot add detail to a source already within the
            # analysis width. Reuse the analysis JPEG in that case.
            reader_snapshot_width = snapshot_width
            if observed_source and isinstance(observed_source.get("width"), int):
                if observed_source["width"] <= analyze_width:
                    reader_snapshot_width = 0
            feeder = None
            frames_this_run = 0
            stderr_task = None
            probe_task = None
            probe_transport = None
            camera_clock = None
            frame_stats_clock = None
            first_output_pts_ms: int | None = None
            first_output_mono: float | None = None
            probe_fds: tuple[int, ...] = ()
            probe_read = None
            failure = ""
            network_timeout = False
            rc = None
            reader_failure_code: str | None = None
            exit_initiator: str | None = None
            reader_generation: int | None = None
            exception_class: str | None = None
            stderr_tail = b""
            last_output_frame_mono: float | None = None
            read_started_at = None
            stdout_read_task: asyncio.Task[bytes] | None = None
            frame_buffer: BoundedAnalysisFrameBuffer | None = None
            consumer_task: asyncio.Task[None] | None = None
            try:
                if reader_snapshot_width:
                    snapshot_frames = cam.snapshot_frames = AnalyzerSnapshotFrames()
                    cam.analysis_snapshot_dropped_oversize = 0
                    cam.analysis_snapshot_dropped_for_limit = 0
                args = build_analyzer_ffmpeg_args(
                    ffmpeg_path=self.config.ffmpeg_path,
                    stream_url=analysis_url,
                    detect_fps=detect_fps,
                    analyze_max_width=analyze_width,
                    vaapi_device=vaapi_device,
                    hwaccel_backend=hwaccel,
                    videotoolbox_format=videotoolbox_format,
                    snapshot_max_width=reader_snapshot_width,
                    snapshot_fd=snapshot_frames.write_fd if snapshot_frames else None,
                    stream_width=int(source_width),
                    stream_height=int(source_height),
                    stdin_flv=local is not None,
                    restrict_rtsp_input=cam.analysis_mode == "profile" and local is None,
                    observe_input=local is None,
                )
                if use_camera_clock and time.monotonic() >= camera_clock_retry_at:
                    camera_clock = CameraClock()
                    if local is not None:
                        # The FPS filter starts at the first input PTS, including a mid-stream
                        # GOP. Keep those absolute media timestamps for the upstream probe.
                        args.insert(1, "-copyts")
                        args = camera_clock.frame_stats_args(args)
                    else:
                        read_fd, write_fd = os.pipe()
                        probe_read = os.fdopen(read_fd, "rb", buffering=0)
                        probe_fds = (write_fd,)
                        args = camera_clock.ffmpeg_args(args, write_fd)
                if camera_clock is None:
                    frame_stats_clock = CameraClock()
                    args = CameraClock.frame_stats_args(args)
                else:
                    frame_stats_clock = camera_clock
                pass_fds = probe_fds + ((snapshot_frames.write_fd,) if snapshot_frames else ())
                proc = await asyncio.create_subprocess_exec(
                    *args,
                    stdin=asyncio.subprocess.PIPE if local is not None else None,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    **(
                        {"env": profile_media_environment()}
                        if cam.analysis_mode == "profile"
                        else {}
                    ),
                    **({"pass_fds": pass_fds} if pass_fds else {}),
                )
                previous_generation = cam.analysis_reader_generation
                if previous_generation:
                    cam.analysis_reader_restarts += 1
                cam.analysis_reader_generation += 1
                reader_generation = cam.analysis_reader_generation
                cam.analysis_reader_process = proc
                cam.analysis_reader_input_observed = None
                cam.analysis_reader_input_id = self._media_input_id(
                    relay.rtsp_url if local is not None and relay is not None else analysis_url
                )
                cam.analysis_reader_started_at = datetime.now(UTC).isoformat()
                cam.analysis_reader_started_mono = time.monotonic()
                cam.analysis_reader_input_mode = "shared_flv" if local is not None else "direct_rtsp"
                cam.analysis_reader_subscription = local
                cam.analysis_reader_loop_stage = "starting"
                cam.analysis_reader_loop_stage_started_mono = cam.analysis_reader_started_mono
                cam.analysis_reader_current_operation = None
                cam.analysis_reader_stdout_wait_started_mono = 0.0
                cam.analysis_reader_current_run_frames = 0
                cam.analysis_reader_current_output_frame_at = None
                cam.analysis_reader_current_output_frame_mono = 0.0
                cam.analysis_reader_current_frame_times.clear()
                cam.analysis_reader_stdout_chunks = 0
                cam.analysis_reader_stdout_bytes_since_frame = 0
                cam.analysis_reader_pending_output_bytes = 0
                cam.analysis_pipeline_last_drop_mono = 0.0
                cam.analysis_reader_last_stdout_chunk_at = None
                cam.analysis_reader_last_stdout_chunk_mono = 0.0
                if previous_generation:
                    cam.analysis_reader_last_restart_at = cam.analysis_reader_started_at
                cam.analysis_reader_first_frame_ms = None
                cam.analysis_output_resolution = None
                cam.analysis_output_measured_at = None
                if local is not None:
                    assert proc.stdin is not None
                    feeder = asyncio.create_task(local.feed(proc.stdin))
                if probe_fds:
                    os.close(probe_fds[0])
                    probe_fds = ()
                if snapshot_frames is not None:
                    await snapshot_frames.start()
                if probe_read is not None and camera_clock is not None:
                    probe_stream = asyncio.StreamReader()
                    probe_transport, _ = await asyncio.get_running_loop().connect_read_pipe(
                        lambda stream=probe_stream: asyncio.StreamReaderProtocol(stream), probe_read
                    )
                    probe_task = asyncio.create_task(camera_clock.read_probe(probe_stream, cam.device_id))
                assert proc.stdout is not None
                if (stderr := getattr(proc, "stderr", None)) is not None:
                    reading_input = False
                    profile_matches = (
                        self._media_input_id(analysis_url) == self._media_input_id(selected_profile.rtsp_url)
                        if selected_profile else None
                    )

                    def observe_input_line(
                        line: bytes,
                        owner=proc,
                        generation=reader_generation,
                        profile_matched=profile_matches,
                    ) -> None:
                        nonlocal reading_input
                        if (
                            cam.analysis_reader_process is not owner
                            or cam.analysis_reader_generation != generation
                            or cam.analysis_generation != task_generation
                            or cam.analysis_reader_input_observed is not None
                        ):
                            return
                        if line.startswith(b"Input #0,"):
                            reading_input = True
                        elif line.startswith(b"Output #"):
                            reading_input = False
                        elif reading_input:
                            observed_input = parse_ffmpeg_video_input(line.decode(errors="replace"))
                            if observed_input:
                                cam.analysis_reader_input_observed = {
                                    **observed_input,
                                    "source": "active_rtsp_reader",
                                    "observedAt": datetime.now(UTC).isoformat(),
                                    "readerGeneration": generation,
                                    "analysisGeneration": task_generation,
                                    "profileMatched": profile_matched,
                                    "fpsSource": "ffmpeg_input_metadata",
                                }

                    stderr_task = asyncio.create_task(
                        frame_stats_clock.read_stderr(
                            stderr, sequence_frames=True,
                            on_stderr_line=observe_input_line if local is None else None,
                        )
                    )
                buf = bytearray()
                last_forced_infer = 0.0
                read_wait_ms = 0.0
                run_timeline_start_ms = cam.analyzer_timeline_ms
                frame_buffer = cam.analysis_frame_buffer = BoundedAnalysisFrameBuffer()
                cam.analysis_consumer_frame_times.clear()
                cam.analysis_consumer_queue_waits_ms.clear()
                cam.analysis_consumer_processing_ms.clear()
                cam.analysis_consumer_last_completed_mono = 0.0
                cam.analysis_consumer_last_frame_age_ms = None
                cam.analysis_consumer_last_processing_ms = None
                cam.analysis_consumer_last_error = None
                cam.analysis_consumer_stage = "waiting_for_frame"
                cam.analysis_consumer_stage_started_mono = time.monotonic()
                run_state: dict[str, int | float | bool | None] = {
                    "source_sequence": 0,
                    "active_sequence": None,
                    "committed": False,
                    "commit_mono": None,
                }

                def record_consumer_completion(
                    frame: AnalysisFrame, processing_started: float,
                    *,
                    state=run_state,
                    buffer=frame_buffer,
                ) -> None:
                    committed = bool(state["committed"])
                    finished = (
                        float(state["commit_mono"])
                        if committed and state["commit_mono"] is not None
                        else time.monotonic()
                    )
                    buffer.complete()
                    cam.analysis_consumer_frame_times.append(finished)
                    while (
                        cam.analysis_consumer_frame_times
                        and finished - cam.analysis_consumer_frame_times[0] > 60
                    ):
                        cam.analysis_consumer_frame_times.popleft()
                    cam.analysis_consumer_last_completed_mono = finished
                    cam.analysis_consumer_last_frame_age_ms = round(
                        max(0.0, (finished - frame.received_mono) * 1000), 2,
                    )
                    cam.analysis_consumer_last_processing_ms = round(
                        max(0.0, (finished - processing_started) * 1000), 2,
                    )
                    cam.analysis_consumer_processing_ms.append(
                        (finished, max(0.0, (finished - processing_started) * 1000))
                    )
                    cam.analysis_status = "active"
                    state["committed"] = False
                    state["commit_mono"] = None

                def clear_consumer_active(*, state=run_state) -> None:
                    state["active_sequence"] = None
                    cam.analysis_consumer_active_sequence = None
                    cam.analysis_consumer_active_started_mono = 0.0
                    cam.analysis_consumer_active_frame_received_mono = 0.0
                    cam.analysis_consumer_stage = "waiting_for_frame"
                    cam.analysis_consumer_stage_started_mono = time.monotonic()

                def frame_is_current(frame: AnalysisFrame) -> bool:
                    return (
                        frame.camera_id == cam.device_id
                        and self._cameras.get(cam.device_id) is cam
                        and cam.analysis_generation == frame.analysis_generation
                        and cam.analysis_reader_generation == frame.reader_generation
                    )

                def update_frame_retention(
                    *,
                    state=run_state,
                    buffer=frame_buffer,
                    snapshots=snapshot_frames,
                    reader_clock=camera_clock,
                ) -> None:
                    assert buffer is not None
                    needed = list(buffer.pending_sequences)
                    active = state["active_sequence"]
                    if active is not None:
                        needed.append(active)
                    if snapshots is not None:
                        snapshots.retain(tuple(needed), active)
                    if reader_clock is not None:
                        reader_clock.discard_frame_timestamps_before(
                            min(needed, default=(state["source_sequence"] or 0) + 1)
                        )

                async def process_frame(
                    frame: AnalysisFrame,
                    *,
                    processing_started_mono: float,
                    reader_clock=camera_clock,
                    subscription=local,
                    snapshots=snapshot_frames,
                    state=run_state,
                ) -> str:
                    nonlocal baseline_seeded, last_forced_infer, read_clock_epoch
                    nonlocal read_clock_offset_ms
                    if not frame_is_current(frame):
                        return FRAME_PROCESS_GENERATION_INVALIDATED
                    if cam.analysis_pending_generation == frame.analysis_generation:
                        # Exercise the actual consumer before committing the route.
                        # Warm-up frames must not mutate tracking or emit events.
                        with self._live_detection():
                            await self._detect_objects(cam, frame.jpeg, frame.received_mono, animal_decisions)
                        if not frame_is_current(frame):
                            return FRAME_PROCESS_GENERATION_INVALIDATED
                        return analysis_result_expiry_reason(
                            frame, processing_started_mono, time.monotonic(),
                        ) or FRAME_PROCESS_COMPLETED
                    now_mono = frame.received_mono
                    read_wall_ms = wall_ms = frame.received_wall_ms
                    stream_ms = frame.stream_ms
                    media_clock = reader_clock
                    clock_epoch = None
                    if reader_clock is not None:
                        if subscription is not None and subscription.camera_clock is not None:
                            media_clock = subscription.camera_clock
                        wall_ms, clock_epoch = await media_clock.frame_timestamp_for_sequence(
                            frame.source_sequence,
                            wall_ms,
                            int(now_mono * 1000),
                            pts_source=reader_clock if media_clock is not reader_clock else None,
                        )
                        stream_ms = max(0, stream_ms + wall_ms - read_wall_ms)
                        if not frame_is_current(frame):
                            return FRAME_PROCESS_GENERATION_INVALIDATED
                        if expiry_reason := analysis_result_expiry_reason(
                            frame, processing_started_mono, time.monotonic(),
                        ):
                            return expiry_reason
                        if frame.source_sequence == 10:
                            LOG.info(
                                "AI Port camera clock cam=%s samples=%d valid=%s correctionMs=%d originMonoMs=%s",
                                cam.device_id, media_clock.samples,
                                media_clock.calibrated and not reader_clock.failed,
                                read_wall_ms - wall_ms, media_clock.origin_mono_ms,
                            )
                    if clock_epoch is None:
                        wall_offset_ms = read_wall_ms - int(now_mono * 1000)
                        if read_clock_offset_ms is None:
                            read_clock_offset_ms = wall_offset_ms
                        elif abs(wall_offset_ms - read_clock_offset_ms) > CLOCK_STEP_TOLERANCE_MS:
                            read_clock_epoch = object()
                            read_clock_offset_ms = wall_offset_ms
                        clock_epoch = read_clock_epoch
                        if frame.relay_timing is not None:
                            # Preserve the source-frame timeline while analysis catches up.
                            behind_ms = max(0, stream_ms - frame.relay_timing[0])
                            if (last_wall_ms := cam.tracker.last_frame_wall_ms) is not None:
                                behind_ms = min(behind_ms, max(0, read_wall_ms - last_wall_ms))
                            wall_ms -= behind_ms
                            stream_ms -= behind_ms

                    frame_bytes = frame.jpeg
                    has_motion = motion_gate.has_motion(frame_bytes)
                    if not baseline_seeded:
                        last_forced_infer = now_mono
                        with self._live_detection():
                            dets = await self._detect_objects(cam, frame_bytes, now_mono, animal_decisions)
                        if not frame_is_current(frame):
                            return FRAME_PROCESS_GENERATION_INVALIDATED
                        if expiry_reason := analysis_result_expiry_reason(
                            frame, processing_started_mono, time.monotonic(),
                        ):
                            return expiry_reason
                        baseline_seeded = True
                        cam.tracker.seed_baseline(dets, wall_ms=wall_ms)
                        cam.basic_detection_counts.update(
                            d.object_type for d in dets if d.object_type in {"person", "vehicle", "animal"}
                        )
                        state["committed"] = True
                        state["commit_mono"] = time.monotonic()
                        return FRAME_PROCESS_COMPLETED

                    package_followup_due = self._package_followup_due(cam, now_mono)
                    tracking = cam.tracker.needs_inference
                    should_infer = not motion_gate.scene_transition and (
                        tracking
                        or has_motion
                        or package_followup_due
                        or (now_mono - last_forced_infer >= 60.0)
                    )
                    if not (should_infer or tracking or cam.tracker.hold_due(wall_ms, stream_ms, clock_epoch)):
                        return FRAME_PROCESS_COMPLETED

                    with self._live_detection() if should_infer else contextlib.nullcontext():
                        all_dets = []
                        faces = None
                        has_vehicle = False
                        package_detections = []
                        package_arrivals = []
                        plate_detections = []
                        plates_to_record = []
                        snapshot_frame = frame_bytes
                        if should_infer:
                            last_forced_infer = now_mono
                            dets = await self._detect_objects(cam, frame_bytes, now_mono, animal_decisions)
                            if not frame_is_current(frame):
                                return FRAME_PROCESS_GENERATION_INVALIDATED
                            if expiry_reason := analysis_result_expiry_reason(
                                frame, processing_started_mono, time.monotonic(),
                            ):
                                return expiry_reason
                            faces = await self._maybe_scan_faces(
                                cam, dets, frame_bytes, now_mono, defer_commit=True,
                            )
                            if not frame_is_current(frame):
                                return FRAME_PROCESS_GENERATION_INVALIDATED
                            if expiry_reason := analysis_result_expiry_reason(
                                frame, processing_started_mono, time.monotonic(),
                            ):
                                return expiry_reason
                            package_detections = await self._maybe_scan_packages(
                                cam, dets, frame_bytes, now_mono, has_motion=has_motion,
                                defer_commit=True,
                            )
                            if not frame_is_current(frame):
                                return FRAME_PROCESS_GENERATION_INVALIDATED
                            if expiry_reason := analysis_result_expiry_reason(
                                frame, processing_started_mono, time.monotonic(),
                            ):
                                return expiry_reason
                            has_vehicle = any(d.object_type == "vehicle" for d in dets)
                            if (
                                not has_vehicle
                                and has_motion
                                and self._lpr_ready_for(cam)
                                and now_mono - cam.lpr_last_mono >= LPR_MOTION_INTERVAL_S
                            ):
                                for plate in await self._scan_plates(cam, frame_bytes, wall_ms, []):
                                    if not frame_is_current(frame):
                                        return FRAME_PROCESS_GENERATION_INVALIDATED
                                    if expiry_reason := analysis_result_expiry_reason(
                                        frame, processing_started_mono, time.monotonic(),
                                    ):
                                        return expiry_reason
                                    det = Detection(
                                        "licensePlate", plate.det_score, plate.box_1000,
                                        plate.box_norm, plate=plate,
                                    )
                                    if cam.tracker.matches_zone(det):
                                        plate_detections.append(det)
                                        plates_to_record.append(plate)

                            if snapshots is not None and (dets or package_detections or plate_detections):
                                snapshot_frame = (
                                    await snapshots.frame(frame.source_sequence) or frame_bytes
                                )
                        if not frame_is_current(frame):
                            return FRAME_PROCESS_GENERATION_INVALIDATED
                        if expiry_reason := analysis_result_expiry_reason(
                            frame, processing_started_mono, time.monotonic(),
                        ):
                            return expiry_reason
                        # Freshness and generation are checked at this synchronous commit boundary.
                        # Once accepted, finish its side effects even if the reader advances later.
                        if should_infer:
                            package_arrivals = self._commit_package_arrivals(
                                cam, package_detections, now_mono,
                            )
                            cam.basic_detection_counts.update(
                                d.object_type for d in dets if d.object_type in {"person", "vehicle", "animal"}
                            )
                            all_dets = dets + package_arrivals + plate_detections
                            cam.detections_processed += len(all_dets)
                        events = cam.tracker.update(
                            all_dets,
                            snapshot_frame,
                            wall_ms=wall_ms,
                            stream_ms=stream_ms,
                            clock_epoch=clock_epoch,
                            frame_timeline_ms=frame.frame_timeline_ms,
                            box_motion_fn=motion_gate.box_has_motion,
                            box_foreground_fn=motion_gate.box_has_foreground,
                            faces=faces,
                        )
                        if should_infer:
                            self._update_package_person_state(cam, dets, now_mono)
                        state["committed"] = True
                        state["commit_mono"] = time.monotonic()
                        await self._record_face_detections(cam, faces or [])
                        await self._record_package_arrivals(cam, package_arrivals)
                        for plate in plates_to_record:
                            await self._record_plate(cam, plate)
                        for ev_payload in events:
                            if media_clock is not None and ev_payload.get("edgeType") in {"enter", "leave"}:
                                LOG.info(
                                    "AI Port camera clock event cam=%s edge=%s readWallMs=%d "
                                    "eventWallMs=%d correctionMs=%d samples=%d valid=%s",
                                    cam.device_id, ev_payload["edgeType"], read_wall_ms, ev_payload["clockWall"],
                                    read_wall_ms - ev_payload["clockWall"], media_clock.samples,
                                    media_clock.calibrated and not (
                                        reader_clock is not None and reader_clock.failed
                                    ),
                                )
                            await self._emit_smart_event(cam, ev_payload)
                        if (
                            now_mono - cam.lpr_last_mono >= LPR_MIN_INTERVAL_S
                            and has_vehicle
                            and self._lpr_ready_for(cam)
                            and frame_is_current(frame)
                        ):
                            tracked_wall_ms = cam.tracker.last_frame_wall_ms
                            assert tracked_wall_ms is not None
                            await self._run_lpr(
                                cam,
                                frame_bytes,
                                tracked_wall_ms,
                                result_is_valid=lambda: (
                                    frame_is_current(frame)
                                    and analysis_result_is_valid(
                                        frame, processing_started_mono, time.monotonic(),
                                    )
                                ),
                            )
                    return FRAME_PROCESS_COMPLETED

                async def consume_frames(
                    *,
                    buffer=frame_buffer,
                    state=run_state,
                    snapshots=snapshot_frames,
                    reader_clock=camera_clock,
                ) -> None:
                    assert buffer is not None
                    while frame := await buffer.get(time.monotonic):
                        state["active_sequence"] = frame.source_sequence
                        state["committed"] = False
                        state["commit_mono"] = None
                        update_frame_retention()
                        cam.analysis_consumer_active_sequence = state["active_sequence"]
                        cam.analysis_consumer_stage = "processing_frame"
                        processing_started = time.monotonic()
                        cam.analysis_consumer_active_started_mono = processing_started
                        cam.analysis_consumer_active_frame_received_mono = frame.received_mono
                        cam.analysis_consumer_stage_started_mono = processing_started
                        if frame_is_current(frame):
                            # Preserve the historical meaning: frames entering the analyzer,
                            # excluding producer-only output frames that were dropped in queue.
                            cam.frames_analyzed += 1
                        cam.analysis_consumer_queue_waits_ms.append(
                            (processing_started, max(0.0, (processing_started - frame.enqueued_mono) * 1000))
                        )
                        try:
                            processing_result = await process_frame(
                                frame, processing_started_mono=processing_started,
                            )
                        except asyncio.CancelledError:
                            if state["committed"]:
                                record_consumer_completion(frame, processing_started)
                                clear_consumer_active()
                            raise
                        except Exception as exc:
                            if state["committed"]:
                                record_consumer_completion(frame, processing_started)
                                clear_consumer_active()
                            cam.analysis_consumer_last_error = type(exc).__name__
                            raise
                        if processing_result == FRAME_PROCESS_COMPLETED:
                            record_consumer_completion(frame, processing_started)
                        else:
                            buffer.record_drop(
                                processing_result
                                if processing_result in {
                                    FRAME_PROCESS_PROCESSING_DEADLINE,
                                    FRAME_PROCESS_RESULT_TOO_OLD,
                                }
                                else FRAME_PROCESS_GENERATION_INVALIDATED
                            )
                            cam.analysis_pipeline_last_drop_mono = time.monotonic()
                        clear_consumer_active()
                        if snapshots is not None or reader_clock is not None:
                            update_frame_retention()

                consumer_task = asyncio.create_task(consume_frames())
                while self._cameras.get(cam.device_id) is cam:
                    cam.analysis_reader_loop_stage = "waiting_for_stdout"
                    cam.analysis_reader_loop_stage_started_mono = time.monotonic()
                    read_started_at = time.monotonic()
                    cam.analysis_reader_stdout_wait_started_mono = read_started_at
                    stdout_read_task = asyncio.create_task(proc.stdout.read(65536))
                    stdout_timeout = 30.0
                    if not cam.analysis_ready_event.is_set():
                        startup_budget = min(
                            ANALYSIS_SWITCH_READY_TIMEOUT_S,
                            float(self._profile_refresh_settings()["analysisActivationTimeoutSeconds"]),
                        )
                        stdout_timeout = max(
                            0.01,
                            startup_budget - (time.monotonic() - cam.analysis_reader_started_mono),
                        )
                    done, _ = await asyncio.wait(
                        (stdout_read_task, consumer_task),
                        timeout=stdout_timeout,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    if consumer_task in done:
                        if stdout_read_task not in done:
                            stdout_read_task.cancel()
                            await asyncio.gather(stdout_read_task, return_exceptions=True)
                            stdout_read_task = None
                        consumer_task.result()
                        raise RuntimeError("analyzer_consumer_stopped_before_reader_eof")
                    if stdout_read_task not in done:
                        stdout_read_task.cancel()
                        await asyncio.gather(stdout_read_task, return_exceptions=True)
                        stdout_read_task = None
                        raise TimeoutError(
                            "analyzer_startup_stdout_timeout"
                            if not cam.analysis_ready_event.is_set()
                            else "analyzer_stdout_read_timeout"
                        )
                    chunk = stdout_read_task.result()
                    stdout_read_task = None
                    chunk_read_wait_ms = (time.monotonic() - read_started_at) * 1000
                    read_wait_ms += chunk_read_wait_ms
                    read_started_at = None
                    if not chunk:
                        exit_initiator = "ffmpeg_stdout_eof"
                        rc = await asyncio.wait_for(proc.wait(), timeout=2.0)
                        frame_buffer.close()
                        await consumer_task
                        consumer_task = None
                        break
                    chunk_mono = time.monotonic()
                    cam.analysis_reader_stdout_wait_started_mono = 0.0
                    cam.analysis_reader_last_stdout_chunk_at = datetime.now(UTC).isoformat()
                    cam.analysis_reader_last_stdout_chunk_mono = chunk_mono
                    cam.analysis_reader_last_stdout_read_wait_ms = round(chunk_read_wait_ms, 2)
                    cam.analysis_reader_last_stdout_chunk_bytes = len(chunk)
                    cam.analysis_reader_stdout_chunks += 1
                    cam.analysis_reader_stdout_bytes_since_frame += len(chunk)
                    buf.extend(chunk)
                    for frame_bytes in iter_jpeg_frames(buf):
                        now_mono = time.monotonic()
                        run_state["source_sequence"] = (run_state["source_sequence"] or 0) + 1
                        source_sequence = run_state["source_sequence"]
                        frames_this_run = source_sequence
                        if source_sequence == 1:
                            cam.analysis_reader_first_frame_ms = round(
                                max(0.0, (now_mono - cam.analysis_reader_started_mono) * 1000), 2,
                            )
                            cam.hwaccel_backend = hwaccel or "software"
                            retrying_videotoolbox_format = False
                            if camera_clock is not None and camera_clock_retry_at:
                                LOG.info(
                                    "AI Port camera clock startup recovered camSuffix=%s",
                                    cam.device_id[-4:],
                                )
                                camera_clock_retry_at = 0.0
                                camera_clock_backoff = 1.0
                        cam.analysis_status = "starting"
                        cam.analysis_failure = None
                        cam.analysis_ready_event.set()
                        if (
                            cam.analysis_output_resolution is None
                            and len(frame_bytes) <= frame_buffer.max_frame_bytes
                        ):
                            try:
                                with Image.open(BytesIO(frame_bytes)) as image:
                                    cam.analysis_output_resolution = (image.width, image.height)
                                    cam.analysis_output_measured_at = datetime.now(UTC).isoformat()
                            except (OSError, ValueError):
                                pass
                        cam.analysis_frame_times.append(now_mono)
                        cam.analysis_reader_current_frame_times.append(now_mono)
                        while (
                            cam.analysis_reader_current_frame_times
                            and now_mono - cam.analysis_reader_current_frame_times[0] > 60
                        ):
                            cam.analysis_reader_current_frame_times.popleft()
                        while cam.analysis_frame_times and now_mono - cam.analysis_frame_times[0] > 60:
                            cam.analysis_frame_times.popleft()
                        last_output_frame_mono = now_mono
                        cam.analysis_reader_current_run_frames = source_sequence
                        frame_observed_at = datetime.now(UTC).isoformat()
                        cam.analysis_reader_current_output_frame_at = frame_observed_at
                        cam.analysis_reader_current_output_frame_mono = now_mono
                        cam.analysis_reader_stdout_bytes_since_frame = 0
                        if cam.analysis_reader_last_unexpected_exit_mono:
                            cam.analysis_reader_last_reconnect_duration_ms = round(
                                max(0.0, now_mono - cam.analysis_reader_last_unexpected_exit_mono)
                                * 1000,
                                2,
                            )
                            cam.analysis_reader_last_reconnect_at = frame_observed_at
                            cam.analysis_reader_last_unexpected_exit_mono = 0.0
                        backoff = 1.0
                        if source_sequence == 1:
                            if cam.analyzer_disconnected_at is not None:
                                run_timeline_start_ms += (
                                    now_mono - cam.analyzer_disconnected_at
                                ) * 1000
                                cam.analyzer_disconnected_at = None
                            read_wait_ms = 0.0
                        # The sampler may see variable-rate or missing source
                        # frames. Output sequence / target FPS is not a clock.
                        pts_ms = (
                            await frame_stats_clock._frame_pts(
                                source_sequence, 0.5, consume=camera_clock is None,
                            )
                            if frame_stats_clock is not None and stderr_task is not None else None
                        )
                        if first_output_mono is None:
                            first_output_mono = now_mono
                            first_output_pts_ms = pts_ms
                        sampled_ms = (
                            max(0, pts_ms - first_output_pts_ms)
                            if pts_ms is not None and first_output_pts_ms is not None
                            else max(0.0, (now_mono - first_output_mono) * 1000)
                        )
                        cam.analyzer_timeline_ms = run_timeline_start_ms + max(
                            sampled_ms, read_wait_ms,
                        )
                        wall_ms, stream_ms = self._camera_clocks(cam, now_mono)
                        timing = (
                            local.frame_timing(sampled_ms, now_mono)
                            if local is not None else None
                        )
                        if timing is not None:
                            cam.record_analyzer_lag(timing[1], now_mono)
                        previous_drops = sum(frame_buffer.dropped.values())
                        frame_disposition = frame_buffer.offer(AnalysisFrame(
                            camera_id=cam.device_id,
                            analysis_generation=task_generation,
                            reader_generation=reader_generation or 0,
                            source_sequence=source_sequence,
                            jpeg=frame_bytes,
                            received_mono=now_mono,
                            received_wall_ms=wall_ms,
                            stream_ms=stream_ms,
                            frame_timeline_ms=round(cam.analyzer_timeline_ms),
                            relay_timing=timing,
                        ))
                        if frame_disposition == "queued":
                            cam.latest_frame = frame_bytes
                            cam.latest_frame_at = now_mono
                        else:
                            # An oversize/rejected JPEG must not persist in the live snapshot cache.
                            cam.latest_frame = b""
                            cam.latest_frame_at = 0.0
                        if sum(frame_buffer.dropped.values()) > previous_drops:
                            cam.analysis_pipeline_last_drop_mono = now_mono
                        update_frame_retention()
                        await asyncio.sleep(0)
                    if bound_jpeg_buffer(buf):
                        frame_buffer.record_drop("jpeg_buffer_overflow")
                        cam.analysis_pipeline_last_drop_mono = time.monotonic()
                    cam.analysis_reader_pending_output_bytes = len(buf)
            except asyncio.CancelledError:
                exit_initiator = "task_cancelled"
                raise
            except Exception as exc:
                failure = str(exc)
                exception_class = type(exc).__name__
                network_timeout = isinstance(exc, (TimeoutError, ConnectionError))
                reader_failure_code = (
                    "reader_start_failed" if proc is None
                    else "reader_read_timeout" if network_timeout
                    else "reader_interrupted"
                )
                exit_initiator = reader_failure_code
                if camera_clock is not None and frames_this_run == 0:
                    details = type(exc).__name__
                else:
                    details = redact_stream_urls(
                        redact_credentials(failure), stream_url=analysis_url
                    ) or type(exc).__name__
                LOG.warning(
                    "AI Port analyzer for camSuffix=%s interrupted (%s)",
                    cam.device_id[-4:],
                    details,
                )
            finally:
                if stdout_read_task is not None and not stdout_read_task.done():
                    stdout_read_task.cancel()
                    await asyncio.gather(stdout_read_task, return_exceptions=True)
                # Let the consumer account for a frame that already committed its
                # synchronous result before reader teardown classifies any active
                # sequence as cancelled or invalidates the remaining queue.
                if consumer_task is not None:
                    if not consumer_task.done():
                        consumer_task.cancel()
                    await asyncio.gather(consumer_task, return_exceptions=True)
                if frame_buffer is not None and consumer_task is not None:
                    stale_generation = (
                        self._cameras.get(cam.device_id) is not cam
                        or cam.analysis_generation != task_generation
                    )
                    consumer_error = (
                        consumer_task.exception()
                        if consumer_task.done() and not consumer_task.cancelled()
                        else None
                    )
                    active_sequence = run_state["active_sequence"]
                    if active_sequence is not None:
                        active_reason = (
                            "generation_invalidated" if stale_generation
                            else "consumer_failed" if consumer_error is not None
                            else "consumer_cancelled"
                        )
                        frame_buffer.record_drop(active_reason)
                        run_state["active_sequence"] = None
                    pending_reason = (
                        "generation_invalidated" if stale_generation
                        else "consumer_failed" if consumer_error is not None
                        else "reader_generation_ended"
                    )
                    frame_buffer.invalidate(pending_reason)
                consumer_task = None
                cam.analysis_consumer_active_sequence = None
                cam.analysis_consumer_active_frame_received_mono = 0.0
                if cam.analysis_consumer_stage not in {"waiting_for_frame", None}:
                    cam.analysis_consumer_stage = "stopped"
                    cam.analysis_consumer_stage_started_mono = time.monotonic()
                if frames_this_run:
                    cam.analyzer_disconnected_at = (
                        read_started_at if read_started_at is not None else time.monotonic()
                    )
                if read_started_at is not None:
                    cam.analysis_reader_last_stdout_read_wait_ms = round(
                        max(0.0, time.monotonic() - read_started_at) * 1000,
                        2,
                    )
                cam.analysis_reader_stdout_wait_started_mono = 0.0
                cam.hwaccel_backend = None
                if local is not None:
                    local.close()
                for fd in probe_fds:
                    os.close(fd)
                current_task = asyncio.current_task()
                cancelled = bool(current_task and current_task.cancelling())
                still_current = self._cameras.get(cam.device_id) is cam
                same_generation = cam.analysis_generation == task_generation
                if cancelled:
                    exit_initiator = "task_cancelled"
                elif not still_current:
                    exit_initiator = "pairing_removed"
                elif cam.stopping_pipelines:
                    exit_initiator = "pipeline_stop"
                elif not same_generation:
                    exit_initiator = "analysis_generation_changed"
                elif exit_initiator is None:
                    exit_initiator = "reader_process_exit"
                run_seconds = (
                    max(0.0, time.monotonic() - cam.analysis_reader_started_mono)
                    if proc is not None
                    else 0.0
                )
                last_output_frame_age_at_stop = (
                    max(0.0, time.monotonic() - last_output_frame_mono)
                    if last_output_frame_mono is not None
                    else None
                )
                cam.analysis_reader_loop_stage = "cleaning_up"
                cam.analysis_reader_loop_stage_started_mono = time.monotonic()
                cam.analysis_reader_current_operation = None
                cleanup_requested = bool(proc is not None and proc.returncode is None)
                cleanup_started_mono = time.monotonic()
                await terminate_process(proc)
                cleanup_duration_ms = round((time.monotonic() - cleanup_started_mono) * 1000, 2)
                unexpected_exit = (
                    not cancelled
                    and still_current
                    and not cam.stopping_pipelines
                    and same_generation
                )
                owns_reader = cam.analysis_reader_process is proc
                exit_code = proc.returncode if proc is not None else None
                exit_signal = _analysis_reader_exit_signal(exit_code)
                if owns_reader and proc is not None:
                    cam.analysis_reader_last_exit_source = (
                        "supervisor_requested_termination"
                        if cleanup_requested
                        else "process_exited_before_cleanup"
                    )
                    cam.analysis_reader_last_cleanup_requested = cleanup_requested
                    cam.analysis_reader_last_cleanup_duration_ms = cleanup_duration_ms
                    cam.analysis_reader_last_exit_initiator = exit_initiator
                    cam.analysis_reader_last_exit_generation = reader_generation
                    cam.analysis_reader_last_exit_pid = getattr(proc, "pid", None)
                    cam.analysis_reader_last_exit_signal = exit_signal
                    cam.analysis_reader_last_run_seconds = round(run_seconds, 2)
                    cam.analysis_reader_last_run_frames = frames_this_run
                    cam.analysis_reader_last_output_frame_age_at_stop_seconds = (
                        round(last_output_frame_age_at_stop, 2)
                        if last_output_frame_age_at_stop is not None
                        else None
                    )
                    cam.analysis_reader_last_exception = exception_class
                if cam.analysis_reader_process is proc and proc is not None:
                    cam.analysis_reader_process = None
                    cam.analysis_reader_input_observed = None
                    cam.analysis_reader_input_id = None
                    cam.analysis_reader_last_exit_at = datetime.now(UTC).isoformat()
                    cam.analysis_reader_last_exit_code = exit_code
                    if unexpected_exit:
                        cam.analysis_reader_last_unexpected_exit_mono = time.monotonic()
                        cam.analysis_reader_last_failure = _analysis_reader_exit_reason(
                            proc.returncode,
                            frames_this_run,
                            reader_failure_code,
                        )
                        cam.analysis_status = "reconnecting"
                elif proc is None and owns_reader:
                    if unexpected_exit:
                        cam.analysis_reader_last_unexpected_exit_mono = time.monotonic()
                        cam.analysis_reader_last_failure = _analysis_reader_exit_reason(
                            None, frames_this_run, reader_failure_code or "reader_start_failed"
                        )
                        cam.analysis_status = "reconnecting"
                if feeder is not None:
                    await feeder
                if snapshot_frames is not None:
                    snapshot_frames.close()
                    await snapshot_frames.wait_closed()
                    cam.analysis_snapshot_dropped_oversize = snapshot_frames.dropped_oversize
                    cam.analysis_snapshot_dropped_for_limit = snapshot_frames.dropped_for_limit
                    cam.snapshot_frames = None
                if probe_task is not None:
                    await probe_task
                if probe_transport is not None:
                    probe_transport.close()
                elif probe_read is not None:
                    probe_read.close()
                if stderr_task is not None:
                    stderr_tail = await stderr_task
                    failure += " " + stderr_tail.decode(errors="replace")
                stderr_category = _analysis_reader_stderr_category(stderr_tail or failure)
                if owns_reader and proc is not None:
                    cam.analysis_reader_last_stderr_category = stderr_category
                if cam.analysis_reader_subscription is local:
                    cam.analysis_reader_subscription = None
                if cam.analysis_reader_process is None:
                    cam.analysis_reader_loop_stage = "reconnecting" if unexpected_exit else "stopped"
                    cam.analysis_reader_loop_stage_started_mono = time.monotonic()
                warning_now = time.monotonic()
                last_warning = cam.analysis_reader_last_warning_mono
                if unexpected_exit and owns_reader and (
                    last_warning is None or warning_now - last_warning >= 30.0
                ):
                    cam.analysis_reader_last_warning_mono = warning_now
                    LOG.warning(
                        "AI Port analyzer reader %s camSuffix=%s pid=%s generation=%s initiator=%s "
                        "exitCode=%s exitSignal=%s runSeconds=%.2f frames=%s stderrCategory=%s "
                        "exception=%s",
                        "exited" if proc is not None else "start_failed",
                        cam.device_id[-4:],
                        getattr(proc, "pid", None) if proc is not None else None,
                        reader_generation,
                        exit_initiator,
                        exit_code,
                        exit_signal,
                        run_seconds,
                        frames_this_run,
                        stderr_category,
                        exception_class,
                    )
            if self._cameras.get(cam.device_id) is not cam:
                break
            if frames_this_run == 0:
                cam.analysis_status = "reconnecting"
                cam.analysis_failure = "reader_disconnected"
            if local is not None and local.overflowed:
                cam.analysis_reader_queue_overflows += 1
            # The relay fed this hardware decoder, which produced no frame: it fell behind until
            # its queue overflowed, or it timed out while live video kept arriving. Either way the
            # network is fine. A cached GOP alone does not count: the camera's video may have stalled.
            decoder_stalled = bool(
                hwaccel and frames_this_run == 0 and local is not None
                and (local.overflowed or (network_timeout and local.live))
            )
            if local is not None and local.source_ended and not decoder_stalled:
                # An upstream restart, or a decoder that fell behind after producing frames, ends
                # this decoder's input. Neither implies a fault with hardware decode or the clock.
                zero_frame_failures = 0
                if local.overflowed:
                    self._warn_analyzer_overflow(cam)
                continue
            # A stream URL (including a camera name or credentials) is not diagnostic text.
            diagnostic = re.sub(r"\w+://\S+", "", failure).strip()
            ffmpeg_failed = proc is None or rc not in (None, 0)
            network_error = _NETWORK_FAILURE.search(diagnostic)
            local_error = ffmpeg_failed and diagnostic and not network_timeout
            hardware_failure = hwaccel and _HARDWARE_FAILURE.search(diagnostic)
            if (
                camera_clock is not None and frames_this_run == 0
                and local_error and not network_error and not hardware_failure
            ):
                camera_clock_retry_at = time.monotonic() + camera_clock_backoff
                LOG.warning(
                    "AI Port camera clock startup failed camSuffix=%s rc=%s; using frame read times "
                    "and retrying on reconnect after %.0fs",
                    cam.device_id[-4:], rc, camera_clock_backoff,
                )
                camera_clock_backoff = min(15.0, camera_clock_backoff * 2)
                continue
            # VideoToolbox may log errors without exiting, leaving stdout stalled.
            stalled_hardware = hwaccel == "videotoolbox" and network_timeout and hardware_failure
            if hwaccel and (decoder_stalled or (not network_error and (local_error or stalled_hardware))):
                # FFmpeg cannot negotiate a download format from the VideoToolbox surface.
                # Try the other bit depth once before giving up on hardware decode.
                if (
                    hwaccel == "videotoolbox"
                    and not retrying_videotoolbox_format
                    and f"invalid output format {videotoolbox_format} for hwframe download"
                    in diagnostic.lower()
                ):
                    videotoolbox_format = "p010le" if videotoolbox_format == "nv12" else "nv12"
                    retrying_videotoolbox_format = True
                    continue
                zero_frame_failures = zero_frame_failures + 1 if frames_this_run == 0 else 0
                if hardware_failure or zero_frame_failures >= 3:
                    cam.hwaccel_disabled = True
                    camera_clock_retry_at = 0.0
                    camera_clock_backoff = 1.0
                    LOG.warning(
                        "AI Port analyzer disabling %s for %s after %s; using software decode",
                        "VA-API" if hwaccel == "vaapi" else "VideoToolbox",
                        cam.device_id,
                        "it produced no frames from the camera stream" if decoder_stalled
                        else f"ffmpeg failure (rc={rc})",
                    )
                    continue
            else:
                zero_frame_failures = 0
            await asyncio.sleep(backoff)
            if frames_this_run == 0:
                backoff = min(15.0, backoff * 2)
