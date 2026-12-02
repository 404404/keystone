from types import SimpleNamespace

import pytest

from keystone.config import Config
from keystone.control import ControlService


@pytest.mark.parametrize(
    ("enabled", "backend", "expected"),
    [
        (True, "clip", True),
        (False, "clip", False),
        (True, "ollama", False),
    ],
)
def test_person_reid_feature_flag(enabled, backend, expected):
    config = Config()
    config.embeddings.enabled = enabled
    config.embeddings.backend = backend
    service = ControlService(
        config,
        SimpleNamespace(mac="", adopted=False),
        client_ssl_context=None,
        expected_fingerprint="",
        job_handler=None,
        queue_status=None,
    )
    assert service.get_info()["featureFlags"]["supportPersonReId"] == {
        "enabled": expected,
        "version": "v1",
    }
