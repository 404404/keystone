"""Per-camera inference scheduling and detection-zone diagnostics."""

from collections.abc import Collection, Sequence
from dataclasses import dataclass
from typing import Protocol

BASIC_TYPES = ("person", "vehicle", "animal")
INFERENCE_MODES = ("adaptive", "fixed")


@dataclass
class FallbackInferenceLimiter:
    """Limit frame inference after a GPU fallback without changing the reader."""

    last_admitted_ms: float | None = None

    def admit(self, timestamp_ms: float, configured_fps: float, fallback_active: bool) -> bool:
        if (fallback_active and configured_fps > 1 and self.last_admitted_ms is not None
                and timestamp_ms - self.last_admitted_ms < 1000):
            return False
        self.last_admitted_ms = timestamp_ms
        return True


class Zone(Protocol):
    polygon: list[tuple[float, float]]
    object_types: set[str] | None


def _covers_frame(zone: Zone) -> bool:
    # Recognize the standard full-frame rectangle. Other polygons may cover the
    # frame too, but their union cannot be inferred from a bounding box.
    points = zone.polygon
    return len(points) == 4 and set(points) == {
        (0.0, 0.0), (1000.0, 0.0), (1000.0, 1000.0), (0.0, 1000.0),
    } and all(
        x1 == x2 or y1 == y2
        for (x1, y1), (x2, y2) in zip(points, points[1:] + points[:1], strict=True)
    )


def detection_coverage(
    kind: str, enabled: Collection[str], zones: Sequence[Zone] | None, exclusions: Sequence[Zone],
) -> dict[str, str]:
    """Describe the same per-class eligibility used by the tracker.

    None means the tracker defaults to the entire frame. An empty list means
    no detection zones. Polygon unions and overlapping exclusions are reported
    conservatively when their exact remaining area is unknown.
    """
    def applies(zone: Zone) -> bool:
        return zone.object_types is None or kind in zone.object_types

    if kind not in enabled:
        return {"coverage": "empty", "reason": "category_disabled"}
    selected = None if zones is None else [z for z in zones if applies(z)]
    if selected == []:
        return {"coverage": "empty", "reason": "no_matching_zone"}
    if selected and any(0 < len(z.polygon) < 3 for z in selected):
        return {"coverage": "unknown", "reason": "invalid_zone_geometry"}
    excluded = [z for z in exclusions if applies(z) and len(z.polygon) >= 3]
    if any(_covers_frame(z) for z in excluded):
        return {"coverage": "empty", "reason": "full_frame_excluded"}
    full = selected is None or any(len(z.polygon) < 3 or _covers_frame(z) for z in selected)
    if excluded:
        return {"coverage": "unknown", "reason": "exclusion_overlap_unknown"}
    if full:
        return {"coverage": "all", "reason": "default_or_full_frame"}
    if selected and len(selected) == 1:
        return {"coverage": "partial", "reason": "configured_zone"}
    return {"coverage": "unknown", "reason": "zone_union_unknown"}


def inference_trigger(
    *, mode: str, scene_transition: bool, tracking: bool, motion: bool,
    small_motion: bool, package: bool, idle: bool, clock_changed: bool, forced: bool,
) -> str:
    """Return the first applicable scheduling reason, or an empty string to skip."""
    if mode == "fixed":
        return "fixed"
    if scene_transition:
        return ""
    for reason, active in (
        ("tracking", tracking), ("motion", motion), ("small_motion", small_motion),
        ("package", package), ("idle_scan", idle), ("clock_change", clock_changed),
        ("safety_scan", forced),
    ):
        if active:
            return reason
    return ""
