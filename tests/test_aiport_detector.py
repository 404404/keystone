from io import BytesIO

import pytest
from PIL import Image

from keystone.aiport_detector import Detection, SmartDetectTracker, SnapshotRingBuffer


def _frame(color):
    buf = BytesIO()
    Image.new("RGB", (320, 180), color).save(buf, format="JPEG")
    return buf.getvalue()


@pytest.mark.parametrize("kind", ["person", "vehicle", "animal"])
def test_event_color_tracks_best_snapshot(kind):
    tracker = SmartDetectTracker(device_id="CAM", snapshots=SnapshotRingBuffer())
    box = (100, 100, 700, 700)
    norm = (0.1, 0.1, 0.8, 0.8)
    for t, hue, score, edge in [(1000, "blue", 0.86, "enter"), (2000, "red", 0.92, "moving")]:
        det = Detection(kind, score, box, norm)
        (payload,) = tracker.update([det], _frame(hue), wall_ms=t, stream_ms=t)
        assert payload["edgeType"] == edge
        expected = None if kind == "animal" else {"val": hue, "confidence": 100}
        assert payload["descriptors"][0]["attributes"]["color"] == expected
    (leave,) = tracker.update([], b"", wall_ms=7000, stream_ms=7000)
    desc = leave["descriptors"][0]
    assert desc["attributes"]["color"] == expected
    assert leave["trackerIDAttrMap"][str(desc["trackerID"])].get("color") == expected


def test_unavailable_crop_preserves_enter_event():
    tracker = SmartDetectTracker(device_id="CAM", snapshots=SnapshotRingBuffer())
    det = Detection("person", 0.95, (0, 0, 500, 500), (0, 0, 0.5, 0.5))
    (enter,) = tracker.update([det], b"", wall_ms=1000, stream_ms=0)
    assert enter["descriptors"][0]["attributes"]["color"] is None
