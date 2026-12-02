"""Protect v1 person Re-ID vectors, calibrated for its 100 - L2 similarity."""

from .embedder import l2_normalize

REID_MODEL = "keystone-clip-reid-v1"


def project_to_reid_1024(embedding: list[float]) -> list[float]:
    """The first 768 standard basis columns of I_1024 form a fixed isometry.

    Scaling the unit sphere to radius 50 makes antipodes 100 units apart,
    preserving cosine ordering under Protect's Euclidean distance operator.
    """
    return [round(50.0 * x, 6) for x in l2_normalize(embedding)] + [0.0] * 256
