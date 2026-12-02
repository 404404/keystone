"""Apache-2.0 YOLOX ONNX object detector, motion gate, and Protect SmartDetect tracker."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import math
import urllib.request
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field
from io import BytesIO
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image

from .brand import USER_AGENT

LOG = logging.getLogger(__name__)

YOLOX_URLS: dict[str, tuple[str, int]] = {
    "yolox_tiny": (
        "https://github.com/Megvii-BaseDetection/YOLOX/releases/download/0.1.1rc0/yolox_tiny.onnx",
        416,
    ),
    "yolox_s": (
        "https://github.com/Megvii-BaseDetection/YOLOX/releases/download/0.1.1rc0/yolox_s.onnx",
        640,
    ),
    "yolox_m": (
        "https://github.com/Megvii-BaseDetection/YOLOX/releases/download/0.1.1rc0/yolox_m.onnx",
        640,
    ),
    "yolox_l": (
        "https://github.com/Megvii-BaseDetection/YOLOX/releases/download/0.1.1rc0/yolox_l.onnx",
        640,
    ),
}

YOLOX_SHA256: dict[str, str] = {
    "yolox_tiny": "427cc366d34e27ff7a03e2899b5e3671425c262ea2291f88bb942bc1cc70b0f7",
    "yolox_s": "c5c2d13e59ae883e6af3b45daea64af4833a4951c92d116ec270d9ddbe998063",
    "yolox_m": "21ff6cfdeb53b013bac2249599e55f00bff3cfdfdab37ed7a4620818c1d15b3f",
    "yolox_l": "7860ae79de6c89a3c1eb72ae9a2756c0ccfbe04b7791bb5880afabd97855a411",
}


def _download_verified(url: str, dest: Path, expected_sha256: str) -> None:
    tmp = dest.with_suffix(dest.suffix + ".part")
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    hasher = hashlib.sha256()
    try:
        with urllib.request.urlopen(req, timeout=120) as resp, tmp.open("wb") as handle:
            while True:
                chunk = resp.read(256 * 1024)
                if not chunk:
                    break
                hasher.update(chunk)
                handle.write(chunk)
        digest = hasher.hexdigest()
        if digest != expected_sha256:
            raise RuntimeError(
                f"SHA-256 mismatch for {dest.name}: expected {expected_sha256}, got {digest}"
            )
        tmp.replace(dest)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise

_REF_ANALYZE_WIDTH = 960.0
_MIN_BOX_PX_AT_REF_WIDTH = 12.0

# COCO-80 class index -> (Protect objectType, optional vehicleType attribute)
_COCO_TO_PROTECT: dict[int, tuple[str, str | None]] = {
    0: ("person", None),
    1: ("vehicle", "bike"),
    2: ("vehicle", "car"),
    3: ("vehicle", "motorcycle"),
    5: ("vehicle", "bus"),
    7: ("vehicle", "truck"),
    14: ("animal", None),  # bird
    15: ("animal", None),  # cat
    16: ("animal", None),  # dog
    17: ("animal", None),  # horse
    18: ("animal", None),  # sheep
    19: ("animal", None),  # cow
    21: ("animal", None),  # bear
}


@dataclass(frozen=True)
class Detection:
    object_type: str  # "person" | "vehicle" | "animal"
    confidence: float  # 0.0..1.0
    box_1000: tuple[int, int, int, int]  # Protect 0..1000 integer [x, y, w, h]
    box_norm: tuple[float, float, float, float]  # [x1, y1, x2, y2] in 0..1
    vehicle_type: str | None = None


def _iou_norm(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> float:
    x1 = max(a[0], b[0])
    y1 = max(a[1], b[1])
    x2 = min(a[2], b[2])
    y2 = min(a[3], b[3])
    inter = max(0.0, x2 - x1) * max(0.0, y2 - y1)
    if inter <= 0.0:
        return 0.0
    area_a = max(0.0, a[2] - a[0]) * max(0.0, a[3] - a[1])
    area_b = max(0.0, b[2] - b[0]) * max(0.0, b[3] - b[1])
    denom = area_a + area_b - inter
    return inter / denom if denom > 0.0 else 0.0


def _box_center_shift(
    a: tuple[float, float, float, float], b: tuple[float, float, float, float]
) -> float:
    """Euclidean distance between box centers in normalized 0..1 coordinates."""
    dx = ((a[0] + a[2]) - (b[0] + b[2])) * 0.5
    dy = ((a[1] + a[3]) - (b[1] + b[3])) * 0.5
    return math.hypot(dx, dy)


def _nms(boxes: np.ndarray, scores: np.ndarray, iou_thresh: float = 0.45) -> list[int]:
    if len(boxes) == 0:
        return []
    x1, y1, x2, y2 = boxes[:, 0], boxes[:, 1], boxes[:, 2], boxes[:, 3]
    areas = np.maximum(0.0, x2 - x1) * np.maximum(0.0, y2 - y1)
    order = scores.argsort()[::-1]
    keep: list[int] = []
    while order.size > 0:
        i = int(order[0])
        keep.append(i)
        if order.size == 1:
            break
        xx1 = np.maximum(x1[i], x1[order[1:]])
        yy1 = np.maximum(y1[i], y1[order[1:]])
        xx2 = np.minimum(x2[i], x2[order[1:]])
        yy2 = np.minimum(y2[i], y2[order[1:]])
        inter = np.maximum(0.0, xx2 - xx1) * np.maximum(0.0, yy2 - yy1)
        iou = inter / np.maximum(1e-6, areas[i] + areas[order[1:]] - inter)
        order = order[1:][iou <= iou_thresh]
    return keep


def _build_yolox_grids(input_size: int) -> tuple[np.ndarray, np.ndarray]:
    grids: list[np.ndarray] = []
    strides: list[np.ndarray] = []
    for stride in (8, 16, 32):
        h = input_size // stride
        w = input_size // stride
        yv, xv = np.meshgrid(np.arange(h), np.arange(w), indexing="ij")
        grid = np.stack((xv, yv), axis=2).reshape(1, -1, 2).astype(np.float32)
        grids.append(grid)
        strides.append(np.full((1, grid.shape[1], 1), stride, dtype=np.float32))
    return np.concatenate(grids, axis=1), np.concatenate(strides, axis=1)


class YoloxDetector:
    """Thread-safe Apache-2.0 YOLOX ONNX detector running on onnxruntime CPU."""

    def __init__(
        self,
        *,
        model_dir: Path,
        variant: str = "yolox_tiny",
        auto_download: bool = True,
        threads: int = 2,
        confidence_threshold: float = 0.45,
        nms_threshold: float = 0.45,
    ) -> None:
        if variant not in YOLOX_URLS:
            raise ValueError(f"Unsupported YOLOX variant {variant!r}; expected {sorted(YOLOX_URLS)}")
        self.model_dir = model_dir
        self.variant = variant
        self.url, self.input_size = YOLOX_URLS[variant]
        self.auto_download = auto_download
        self.threads = max(1, threads)
        self.confidence_threshold = confidence_threshold
        self.nms_threshold = nms_threshold

        self._session: Any = None
        self._input_name: str = "images"
        self._grids, self._strides = _build_yolox_grids(self.input_size)
        self._lock = asyncio.Lock()

    @property
    def model_path(self) -> Path:
        return self.model_dir / f"{self.variant}.onnx"

    async def prepare(self) -> None:
        async with self._lock:
            if self._session is not None:
                return
            await asyncio.to_thread(self._load_sync)

    def _load_sync(self) -> None:
        import onnxruntime as ort

        self.model_dir.mkdir(parents=True, exist_ok=True)
        if not self.model_path.is_file():
            if not self.auto_download:
                raise FileNotFoundError(f"YOLOX model missing: {self.model_path}")
            LOG.info("Downloading Apache-2.0 %s ONNX model -> %s", self.variant, self.model_path)
            _download_verified(self.url, self.model_path, YOLOX_SHA256[self.variant])

        opts = ort.SessionOptions()
        opts.intra_op_num_threads = self.threads
        opts.inter_op_num_threads = 1
        self._session = ort.InferenceSession(
            str(self.model_path), sess_options=opts, providers=["CPUExecutionProvider"]
        )
        self._input_name = self._session.get_inputs()[0].name
        LOG.info(
            "Loaded %s ONNX detector from %s (input=%dx%d, threads=%d)",
            self.variant,
            self.model_path,
            self.input_size,
            self.input_size,
            self.threads,
        )

    async def detect(self, image_bytes: bytes) -> list[Detection]:
        await self.prepare()
        return await asyncio.to_thread(self._detect_sync, image_bytes)

    def _detect_sync(self, image_bytes: bytes) -> list[Detection]:
        with Image.open(BytesIO(image_bytes)) as img:
            rgb = img.convert("RGB")
            orig_w, orig_h = rgb.size
            if orig_w <= 0 or orig_h <= 0:
                return []
            ratio = min(self.input_size / orig_w, self.input_size / orig_h)
            new_w = max(1, int(round(orig_w * ratio)))
            new_h = max(1, int(round(orig_h * ratio)))
            resized = rgb.resize((new_w, new_h), Image.Resampling.BILINEAR)

        # Official YOLOX preprocessing: BGR, 0..255 float32, padded with 114
        canvas = np.full((self.input_size, self.input_size, 3), 114.0, dtype=np.float32)
        arr_rgb = np.asarray(resized, dtype=np.float32)
        canvas[:new_h, :new_w, :] = arr_rgb[:, :, ::-1]  # RGB -> BGR
        blob = np.ascontiguousarray(canvas.transpose(2, 0, 1)[None, ...])

        raw = self._session.run(None, {self._input_name: blob})[0]
        preds = raw.copy()
        preds[..., :2] = (preds[..., :2] + self._grids) * self._strides
        preds[..., 2:4] = np.exp(np.clip(preds[..., 2:4], -10.0, 10.0)) * self._strides
        pred = preds[0]  # (N, 85)

        obj_conf = pred[:, 4:5]
        cls_probs = pred[:, 5:]
        scores_mat = obj_conf * cls_probs
        cls_ids = scores_mat.argmax(axis=1)
        scores = scores_mat[np.arange(scores_mat.shape[0]), cls_ids]

        mask = scores >= self.confidence_threshold
        if not np.any(mask):
            return []

        pred_f = pred[mask]
        cls_f = cls_ids[mask]
        scores_f = scores[mask]

        cx, cy, bw, bh = pred_f[:, 0], pred_f[:, 1], pred_f[:, 2], pred_f[:, 3]
        x1 = np.clip((cx - bw * 0.5) / ratio, 0.0, orig_w)
        y1 = np.clip((cy - bh * 0.5) / ratio, 0.0, orig_h)
        x2 = np.clip((cx + bw * 0.5) / ratio, 0.0, orig_w)
        y2 = np.clip((cy + bh * 0.5) / ratio, 0.0, orig_h)
        boxes_xyxy = np.stack((x1, y1, x2, y2), axis=1)

        out: list[Detection] = []
        # Per Protect-class NMS so overlapping car+truck labels collapse cleanly
        grouped: dict[str, list[int]] = {}
        for idx, cid in enumerate(cls_f.tolist()):
            mapped = _COCO_TO_PROTECT.get(cid)
            if mapped is None:
                continue
            grouped.setdefault(mapped[0], []).append(idx)

        # Drop boxes under 12px at the historical 960px analyzer width. Scale the floor with the
        # frame so aiport.analyze_max_width=416/640 keeps the same normalized minimum size
        # instead of silently discarding small/distant objects.
        min_side_px = _MIN_BOX_PX_AT_REF_WIDTH * min(1.0, orig_w / _REF_ANALYZE_WIDTH)

        for obj_type, indices in grouped.items():
            idx_arr = np.array(indices, dtype=np.int64)
            keep = _nms(boxes_xyxy[idx_arr], scores_f[idx_arr], self.nms_threshold)
            for k in keep:
                orig_idx = int(idx_arr[k])
                bx1, by1, bx2, by2 = boxes_xyxy[orig_idx].tolist()
                if (bx2 - bx1) < min_side_px or (by2 - by1) < min_side_px:
                    continue
                nx1, ny1, nx2, ny2 = bx1 / orig_w, by1 / orig_h, bx2 / orig_w, by2 / orig_h
                box_1000 = (
                    int(round(nx1 * 1000.0)),
                    int(round(ny1 * 1000.0)),
                    max(1, int(round((nx2 - nx1) * 1000.0))),
                    max(1, int(round((ny2 - ny1) * 1000.0))),
                )
                _, vtype = _COCO_TO_PROTECT[int(cls_f[orig_idx])]
                out.append(
                    Detection(
                        object_type=obj_type,
                        confidence=float(scores_f[orig_idx]),
                        box_1000=box_1000,
                        box_norm=(nx1, ny1, nx2, ny2),
                        vehicle_type=vtype,
                    )
                )
        return out


class MotionGate:
    """Sub-millisecond grayscale frame differencing to skip YOLO on static frames."""

    def __init__(
        self,
        threshold: float = 1.8,
        *,
        pixel_delta: float = 22.0,
        active_fraction: float = 0.012,
    ) -> None:
        self.threshold = threshold
        self.pixel_delta = pixel_delta
        self.active_fraction = active_fraction
        self._prev: np.ndarray | None = None
        self._last_local_diff: np.ndarray | None = None

    def has_motion(self, jpeg_bytes: bytes) -> bool:
        with Image.open(BytesIO(jpeg_bytes)) as img:
            gray = np.asarray(
                img.convert("L").resize((160, 90), Image.Resampling.BILINEAR),
                dtype=np.float32,
            )
        if self._prev is None:
            self._prev = gray
            self._last_local_diff = None
            return True
        delta = gray - self._prev
        self._prev = gray
        diff = np.abs(delta)
        # Exposure/IR-compensated local motion map for per-detection gating
        self._last_local_diff = np.abs(delta - float(np.median(delta)))
        if float(np.mean(diff)) >= self.threshold:
            return True
        return float(np.mean(diff >= self.pixel_delta)) >= self.active_fraction

    def box_has_motion(
        self,
        box_norm: tuple[float, float, float, float],
        *,
        pixel_delta: float = 18.0,
        min_active_fraction: float = 0.04,
        min_mean: float = 3.0,
    ) -> bool:
        """Return True if local (exposure-compensated) motion occurred inside box_norm."""
        diff = self._last_local_diff
        if diff is None:
            return True
        h, w = diff.shape
        x1 = max(0, min(w - 1, int(box_norm[0] * w)))
        y1 = max(0, min(h - 1, int(box_norm[1] * h)))
        x2 = max(x1 + 1, min(w, int(math.ceil(box_norm[2] * w))))
        y2 = max(y1 + 1, min(h, int(math.ceil(box_norm[3] * h))))
        roi = diff[y1:y2, x1:x2]
        if roi.size == 0:
            return False
        if float(np.mean(roi)) >= min_mean:
            return True
        return float(np.mean(roi >= pixel_delta)) >= min_active_fraction


class SnapshotRingBuffer:
    """Bounded LRU cache storing cropped and full-FOV JPEGs for Protect DS GetRequest uploads."""

    def __init__(self, max_items: int = 128) -> None:
        self._max = max_items
        self._store: OrderedDict[str, bytes] = OrderedDict()

    def put(self, filename: str, data: bytes) -> None:
        self._store[filename] = data
        self._store.move_to_end(filename)
        while len(self._store) > self._max:
            self._store.popitem(last=False)

    def get(self, filename: str) -> bytes | None:
        return self._store.get(filename)


def crop_detection_jpeg(
    frame_bytes: bytes, box_norm: tuple[float, float, float, float], *, margin: float = 0.15
) -> tuple[bytes, int, int]:
    """Crop padded object region from frame JPEG -> (jpeg_bytes, width, height)."""
    with Image.open(BytesIO(frame_bytes)) as img:
        rgb = img.convert("RGB")
        w, h = rgb.size
        x1, y1, x2, y2 = box_norm
        dx = (x2 - x1) * margin
        dy = (y2 - y1) * margin
        cx1 = max(0, int((x1 - dx) * w))
        cy1 = max(0, int((y1 - dy) * h))
        cx2 = min(w, max(cx1 + 16, int((x2 + dx) * w)))
        cy2 = min(h, max(cy1 + 16, int((y2 + dy) * h)))
        crop = rgb.crop((cx1, cy1, cx2, cy2))
        crop.thumbnail((512, 512), Image.Resampling.LANCZOS)
        buf = BytesIO()
        crop.save(buf, format="JPEG", quality=85)
        return buf.getvalue(), crop.size[0], crop.size[1]


@dataclass
class SmartZone:
    """Protect smart detection or exclude zone polygon in 0..1000 camera coordinates."""

    zone_id: int
    polygon: list[tuple[float, float]]
    object_types: set[str] | None = None


def point_in_polygon(px: float, py: float, polygon: list[tuple[float, float]]) -> bool:
    """Ray-casting point-in-polygon test in 2D camera coordinates."""
    n = len(polygon)
    if n < 3:
        return True
    inside = False
    x1, y1 = polygon[-1]
    for x2, y2 in polygon:
        if ((y1 > py) != (y2 > py)) and (px < (x2 - x1) * (py - y1) / (y2 - y1) + x1):
            inside = not inside
        x1, y1 = x2, y2
    return inside


def parse_protect_zones(raw_zones: Any) -> list[SmartZone]:
    """Parse Protect ChangeSmartDetectSettings zones/excludeZones map into SmartZone polygons."""
    if not isinstance(raw_zones, dict):
        return []
    parsed: list[SmartZone] = []
    for key, val in raw_zones.items():
        if not isinstance(val, dict):
            continue
        try:
            zid = int(key)
        except (ValueError, TypeError):
            continue
        coord = val.get("coord")
        polygon: list[tuple[float, float]] = []
        if isinstance(coord, list) and len(coord) >= 6 and len(coord) % 2 == 0:
            try:
                polygon = [
                    (float(coord[i]), float(coord[i + 1]))
                    for i in range(0, len(coord), 2)
                ]
            except (ValueError, TypeError):
                polygon = []
        raw_types = val.get("objectTypes")
        obj_types = (
            {str(t) for t in raw_types if isinstance(t, str)}
            if isinstance(raw_types, list)
            else None
        )
        parsed.append(SmartZone(zone_id=zid, polygon=polygon, object_types=obj_types))
    return sorted(parsed, key=lambda z: z.zone_id)


@dataclass
class _Track:
    tracker_id: int
    object_type: str
    vehicle_type: str | None
    box_norm: tuple[float, float, float, float]
    box_1000: tuple[int, int, int, int]
    confidence: float
    first_seen_ms: int
    last_seen_ms: int
    zones: list[int] = field(default_factory=lambda: [1])
    hits: int = 1
    confirmed: bool = False
    best_conf: float = 0.0
    best_wall_ms: int = 0
    best_stream_ms: int = 0
    best_box_norm: tuple[float, float, float, float] = (0.0, 0.0, 1.0, 1.0)
    best_box_1000: tuple[int, int, int, int] = (0, 0, 1000, 1000)
    best_frame_bytes: bytes = b""
    anchor_box_norm: tuple[float, float, float, float] = (0.0, 0.0, 1.0, 1.0)
    last_moved_ms: int = 0
    stationary: bool = False
    wake_hits: int = 0
    missed_frames: int = 0


@dataclass
class SmartDetectTracker:
    """Multi-object tracker emitting Protect 7.3.74 EventSmartDetect enter/moving/leave payloads."""

    device_id: str
    snapshots: SnapshotRingBuffer
    allowed_types: set[str] = field(default_factory=lambda: {"person", "vehicle", "animal"})
    zones: list[SmartZone] | None = None
    exclude_zones: list[SmartZone] = field(default_factory=list)
    confirm_hits: int = 2
    instant_confirm_conf: float = 0.80
    leave_grace_ms: int = 3500
    max_event_ms: int = 60_000
    moving_interval_ms: int = 500
    stationary_timeout_ms: int = 12_000
    stationary_iou: float = 0.80
    stationary_shift: float = 0.035
    wake_iou: float = 0.72
    wake_shift: float = 0.05
    stationary_expire_frames: int = 5
    stationary_expire_ms: int = 15_000

    _next_id: int = 1000
    _tracks: dict[int, _Track] = field(default_factory=dict)
    _event_open: bool = False
    _event_started_ms: int = 0
    _event_tracks: dict[int, _Track] = field(default_factory=dict)
    _last_moving_ms: int = 0

    @property
    def active(self) -> bool:
        return self._event_open or any(not tr.stationary for tr in self._tracks.values())

    def seed_baseline(self, detections: list[Detection], *, wall_ms: int) -> None:
        """Seed pre-existing objects on startup as stationary so parked cars do not alert on restart."""
        if self._tracks or self._event_open:
            return
        for det in detections:
            zids = self._matching_zones(det)
            if not zids:
                continue
            tid = self._next_id
            self._next_id += 1
            self._tracks[tid] = _Track(
                tracker_id=tid,
                object_type=det.object_type,
                vehicle_type=det.vehicle_type,
                box_norm=det.box_norm,
                box_1000=det.box_1000,
                confidence=det.confidence,
                first_seen_ms=wall_ms,
                last_seen_ms=wall_ms,
                zones=zids,
                hits=1,
                confirmed=True,
                anchor_box_norm=det.box_norm,
                last_moved_ms=wall_ms,
                stationary=True,
            )

    def _matching_zones(self, det: Detection) -> list[int]:
        if det.object_type not in self.allowed_types:
            return []
        x, y, w, h = det.box_1000
        cx, cy = x + w * 0.5, y + h * 0.5
        bx, by = cx, min(1000.0, float(y + h))

        for ez in self.exclude_zones:
            if ez.object_types is not None and det.object_type not in ez.object_types:
                continue
            if len(ez.polygon) >= 3 and point_in_polygon(cx, cy, ez.polygon):
                return []

        if self.zones is None:
            return [1]

        matched: list[int] = []
        for z in self.zones:
            if z.object_types is not None and det.object_type not in z.object_types:
                continue
            if len(z.polygon) < 3 or point_in_polygon(cx, cy, z.polygon) or point_in_polygon(bx, by, z.polygon):
                matched.append(z.zone_id)
        return matched

    def update(
        self,
        detections: list[Detection],
        frame_bytes: bytes,
        *,
        wall_ms: int,
        stream_ms: int,
        box_motion_fn: Callable[[tuple[float, float, float, float]], bool] | None = None,
    ) -> list[dict[str, Any]]:
        """Process one frame's detections; returns 0..2 EventSmartDetect payload dicts."""
        filtered: list[tuple[Detection, list[int]]] = []
        for d in detections:
            zids = self._matching_zones(d)
            if zids:
                filtered.append((d, zids))
        matched_tids: set[int] = set()

        for det, zids in filtered:
            best_tid: int | None = None
            best_iou = 0.25
            for tid, tr in self._tracks.items():
                if tid in matched_tids or tr.object_type != det.object_type:
                    continue
                iou = _iou_norm(tr.box_norm, det.box_norm)
                if tr.stationary:
                    iou = max(iou, _iou_norm(tr.anchor_box_norm, det.box_norm))
                if iou > best_iou:
                    best_iou = iou
                    best_tid = tid

            if best_tid is not None:
                tr = self._tracks[best_tid]
                tr.box_norm = det.box_norm
                tr.box_1000 = det.box_1000
                tr.confidence = det.confidence
                tr.last_seen_ms = wall_ms
                tr.zones = zids
                tr.hits += 1
                tr.missed_frames = 0
                if det.vehicle_type:
                    tr.vehicle_type = det.vehicle_type

                if tr.stationary:
                    iou_anchor = _iou_norm(tr.anchor_box_norm, det.box_norm)
                    shift_anchor = _box_center_shift(tr.anchor_box_norm, det.box_norm)
                    if iou_anchor < self.wake_iou or shift_anchor >= self.wake_shift:
                        tr.wake_hits += 1
                        big_move = iou_anchor < 0.45 or shift_anchor >= 0.12
                        if tr.wake_hits >= 2 or big_move:
                            # Stationary object started moving -> promote to fresh active track
                            del self._tracks[best_tid]
                            new_tid = self._next_id
                            self._next_id += 1
                            tr.tracker_id = new_tid
                            tr.stationary = False
                            tr.wake_hits = 0
                            tr.confirmed = True
                            tr.first_seen_ms = wall_ms
                            tr.last_moved_ms = wall_ms
                            tr.anchor_box_norm = det.box_norm
                            tr.best_conf = det.confidence
                            tr.best_wall_ms = wall_ms
                            tr.best_stream_ms = stream_ms
                            tr.best_box_norm = det.box_norm
                            tr.best_box_1000 = det.box_1000
                            tr.best_frame_bytes = frame_bytes
                            self._tracks[new_tid] = tr
                            matched_tids.add(new_tid)
                            continue
                    else:
                        tr.wake_hits = 0
                    matched_tids.add(best_tid)
                    continue

                if not tr.confirmed:
                    if box_motion_fn is None or box_motion_fn(det.box_norm):
                        if tr.hits >= self.confirm_hits or det.confidence >= self.instant_confirm_conf:
                            tr.confirmed = True
                    else:
                        # Static background artifact (e.g. IR shed wall / tree trunk): do not confirm
                        tr.hits = max(1, tr.hits - 1)

                iou_anchor = _iou_norm(tr.anchor_box_norm, det.box_norm)
                shift_anchor = _box_center_shift(tr.anchor_box_norm, det.box_norm)
                moved = iou_anchor < self.stationary_iou or shift_anchor >= self.stationary_shift
                if moved:
                    tr.anchor_box_norm = det.box_norm
                    tr.last_moved_ms = wall_ms
                elif (
                    self.stationary_timeout_ms > 0
                    and (wall_ms - tr.last_moved_ms) >= self.stationary_timeout_ms
                ):
                    tr.stationary = True
                    tr.wake_hits = 0

                if not tr.stationary and (
                    (moved and det.confidence >= tr.best_conf)
                    or det.confidence >= tr.best_conf + 0.01
                ):
                    tr.best_conf = det.confidence
                    tr.best_wall_ms = wall_ms
                    tr.best_stream_ms = stream_ms
                    tr.best_box_norm = det.box_norm
                    tr.best_box_1000 = det.box_1000
                    tr.best_frame_bytes = frame_bytes
                matched_tids.add(best_tid)
            else:
                if box_motion_fn is not None and not box_motion_fn(det.box_norm):
                    # Ignore static background false positives that show no local pixel motion
                    continue
                tid = self._next_id
                self._next_id += 1
                confirmed = det.confidence >= self.instant_confirm_conf or self.confirm_hits <= 1
                self._tracks[tid] = _Track(
                    tracker_id=tid,
                    object_type=det.object_type,
                    vehicle_type=det.vehicle_type,
                    box_norm=det.box_norm,
                    box_1000=det.box_1000,
                    confidence=det.confidence,
                    first_seen_ms=wall_ms,
                    last_seen_ms=wall_ms,
                    zones=zids,
                    hits=1,
                    confirmed=confirmed,
                    best_conf=det.confidence,
                    best_wall_ms=wall_ms,
                    best_stream_ms=stream_ms,
                    best_box_norm=det.box_norm,
                    best_box_1000=det.box_1000,
                    best_frame_bytes=frame_bytes,
                    anchor_box_norm=det.box_norm,
                    last_moved_ms=wall_ms,
                )
                matched_tids.add(tid)

        # Expire stale tracks (keep stationary parked tracks across brief occlusions/sleeps)
        expired: list[int] = []
        for tid, tr in self._tracks.items():
            if tid in matched_tids:
                continue
            tr.missed_frames += 1
            if tr.stationary:
                if (
                    tr.missed_frames >= self.stationary_expire_frames
                    and (wall_ms - tr.last_seen_ms) > self.stationary_expire_ms
                ):
                    expired.append(tid)
            elif (wall_ms - tr.last_seen_ms) > self.leave_grace_ms:
                expired.append(tid)
        for tid in expired:
            del self._tracks[tid]

        confirmed_active = [
            tr for tr in self._tracks.values() if tr.confirmed and not tr.stationary
        ]
        for tr in confirmed_active:
            self._event_tracks[tr.tracker_id] = tr

        events: list[dict[str, Any]] = []

        # Force-close very long events so Protect + AI Key caption them promptly
        if self._event_open and (wall_ms - self._event_started_ms >= self.max_event_ms or not confirmed_active):
            events.append(self._build_leave_payload(wall_ms=wall_ms, stream_ms=stream_ms))
            self._event_open = False
            self._event_tracks.clear()
            if not confirmed_active:
                return events
            # Reset best-snapshot state on surviving tracks so the new event never reuses old snapshots
            for tr in confirmed_active:
                tr.first_seen_ms = wall_ms
                if tr.tracker_id in matched_tids:
                    tr.best_conf = tr.confidence
                    tr.best_wall_ms = wall_ms
                    tr.best_stream_ms = stream_ms
                    tr.best_box_norm = tr.box_norm
                    tr.best_box_1000 = tr.box_1000
                    tr.best_frame_bytes = frame_bytes
                else:
                    tr.best_conf = 0.0
                    tr.best_wall_ms = wall_ms
                    tr.best_stream_ms = stream_ms
                    tr.best_frame_bytes = b""
                self._event_tracks[tr.tracker_id] = tr

        if confirmed_active and not self._event_open:
            self._event_open = True
            self._event_started_ms = wall_ms
            self._last_moving_ms = wall_ms
            events.append(self._build_payload("enter", confirmed_active, wall_ms=wall_ms, stream_ms=stream_ms))
        elif confirmed_active and self._event_open and wall_ms - self._last_moving_ms >= self.moving_interval_ms:
            self._last_moving_ms = wall_ms
            events.append(self._build_payload("moving", confirmed_active, wall_ms=wall_ms, stream_ms=stream_ms))

        return events

    def _descriptor(self, tr: _Track, wall_ms: int, *, use_best: bool = False) -> dict[str, Any]:
        conf_val = tr.best_conf if (use_best and tr.best_conf > 0) else tr.confidence
        box_1000 = tr.best_box_1000 if (use_best and tr.best_conf > 0) else tr.box_1000
        ts_val = tr.best_wall_ms if (use_best and tr.best_wall_ms > 0) else wall_ms
        conf_int = max(1, min(99, round(conf_val * 100)))
        attrs: dict[str, Any] = {"color": None, "faceMask": None, "vehicleType": None}
        if tr.object_type == "vehicle" and tr.vehicle_type:
            attrs["vehicleType"] = {"confidence": conf_int, "val": tr.vehicle_type}
        return {
            "attributes": attrs,
            "confidenceLevel": conf_int,
            "coord": [int(v) for v in box_1000],
            "coord3d": [-1, -1],
            "depth": None,
            "duration": max(500, wall_ms - tr.first_seen_ms),
            "firstShownTimeMs": tr.first_seen_ms,
            "idleSinceTimeMs": 0,
            "intelligenceZones": [],
            "licensePlate": None,
            "lines": [],
            "loiterZones": [],
            "matchedId": None,
            "name": "",
            "objectType": tr.object_type,
            "speed": None,
            "stationary": False,
            "timestamp": ts_val,
            "trackerID": int(tr.tracker_id),
            "zones": list(tr.zones) or [1],
        }

    def _zones_status(self, tracks: list[_Track], edge_type: str, *, use_best: bool = False) -> dict[str, Any]:
        per_zone: dict[int, int] = {}
        for tr in tracks:
            lvl = max(1, min(99, round((tr.best_conf if use_best else tr.confidence) * 100)))
            for zid in tr.zones or [1]:
                if lvl > per_zone.get(zid, 0):
                    per_zone[zid] = lvl
        if not per_zone:
            per_zone[1] = 0
        return {str(zid): {"level": lvl, "status": edge_type} for zid, lvl in sorted(per_zone.items())}

    def _build_payload(
        self,
        edge_type: str,
        tracks: list[_Track],
        *,
        wall_ms: int,
        stream_ms: int,
    ) -> dict[str, Any]:
        return {
            "deviceID": self.device_id,
            "clockWall": wall_ms,
            "clockStream": stream_ms,
            "clockStreamRate": 1000,
            "edgeType": edge_type,
            "descriptors": [self._descriptor(tr, wall_ms) for tr in tracks],
            "zonesStatus": self._zones_status(tracks, edge_type),
            "linesStatus": None,
            "loiterZonesStatus": None,
            "intelligenceZonesStatus": None,
            "tamperStatus": None,
            "smartDetectSnapshots": None,
            "smartDetectSnapshotFullFoV": "",
            "trackerIDAttrMap": None,
        }

    def _build_leave_payload(self, *, wall_ms: int, stream_ms: int) -> dict[str, Any]:
        snaps: list[dict[str, Any]] = []
        attr_map: dict[str, dict[str, Any]] = {}
        full_fov_name = ""
        full_fov_w = 0
        full_fov_h = 0

        # Keep top 4 highest-confidence tracks from this event
        ranked = sorted(self._event_tracks.values(), key=lambda t: -t.best_conf)[:4]
        for tr in ranked:
            if not tr.best_frame_bytes:
                continue
            crop_bytes, cw, ch = crop_detection_jpeg(tr.best_frame_bytes, tr.best_box_norm)
            fname = f"smartdetectsnap_zone_{tr.tracker_id}_{tr.best_wall_ms}.jpg"
            self.snapshots.put(fname, crop_bytes)

            if not full_fov_name:
                full_fov_name = f"smartdetectsnap_zone_fullfov_{tr.tracker_id}_{tr.best_wall_ms}.jpg"
                self.snapshots.put(full_fov_name, tr.best_frame_bytes)
                with Image.open(BytesIO(tr.best_frame_bytes)) as full_img:
                    full_fov_w, full_fov_h = full_img.size

            conf_int = max(1, min(99, round(tr.best_conf * 100)))
            x, y, bw, bh = tr.best_box_1000
            snaps.append(
                {
                    "trackerID": int(tr.tracker_id),
                    "clockBestWall": tr.best_wall_ms,
                    "clockBestMonotonic": tr.best_stream_ms,
                    "smartDetectSnapshot": fname,
                    "smartDetectSnapshotType": tr.object_type,
                    "smartDetectSnapshotWidth": cw,
                    "smartDetectSnapshotHeight": ch,
                    "smartDetectHeatmap": "",
                    "boundingBox": [int(x), int(y), int(bw), int(bh)],
                }
            )
            entry: dict[str, Any] = {
                "objectType": tr.object_type,
                "confidence": conf_int,
                "zone": list(tr.zones) or [1],
                "trackerId": int(tr.tracker_id),
            }
            if tr.object_type == "vehicle" and tr.vehicle_type:
                entry["vehicleType"] = {"confidence": conf_int, "val": tr.vehicle_type}
            attr_map[str(tr.tracker_id)] = entry

        return {
            "deviceID": self.device_id,
            "clockWall": wall_ms,
            "clockStream": stream_ms,
            "clockStreamRate": 1000,
            "edgeType": "leave",
            "descriptors": [self._descriptor(tr, wall_ms, use_best=True) for tr in ranked],
            "zonesStatus": self._zones_status(ranked, "leave", use_best=True),
            "linesStatus": None,
            "loiterZonesStatus": None,
            "intelligenceZonesStatus": None,
            "tamperStatus": None,
            "smartDetectSnapshots": snaps or None,
            "smartDetectSnapshotFullFoV": full_fov_name,
            "smartDetectSnapshotFullFoVWidth": full_fov_w,
            "smartDetectSnapshotFullFoVHeight": full_fov_h,
            "trackerIDAttrMap": attr_map or None,
        }
