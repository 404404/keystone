"""Standalone CLIP must use the local CLIP backend."""
import pytest

from keystone.config import Config


def test_standalone_clip_rejects_text_only_backend(tmp_path):
    config = Config(state_dir=tmp_path)
    config.aiport.local_clip_enabled = True
    config.embeddings.backend = "ollama"
    with pytest.raises(ValueError, match="local_clip_enabled requires"):
        config.resolve_defaults()
