import math

import pytest

from keystone.reid import project_to_reid_1024


@pytest.mark.parametrize(("cosine", "similarity"), [(0.95, 84.19), (0.85, 72.61), (0.40, 45.23)])
def test_protect_euclidean_calibration(cosine, similarity):
    a = project_to_reid_1024([2.0] + [0.0] * 767)
    b = project_to_reid_1024([cosine, math.sqrt(1 - cosine**2)] + [0.0] * 766)
    assert len(a) == len(b) == 1024
    assert math.hypot(*b) == pytest.approx(50.0)
    assert 100 - math.dist(a, b) == pytest.approx(similarity, abs=0.01)
    assert a == project_to_reid_1024([1.0] + [0.0] * 767)


@pytest.mark.parametrize("vector", [[1.0], [0.0] * 768, [math.nan] * 768])
def test_invalid_embedding(vector):
    with pytest.raises(ValueError):
        project_to_reid_1024(vector)
