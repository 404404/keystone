"""Regression contracts for upstream replacements retained by the integration."""

from io import BytesIO

import pytest
from keystone_perception.media_ops import prepare_inline_image
from keystone_perception.vlm import VisionClient
from PIL import Image


def image_bytes(fmt):
    out = BytesIO()
    Image.new("RGB", (32, 16), color="white").save(out, format=fmt)
    return out.getvalue()


def test_inline_image_preserves_valid_data_and_rejects_invalid_data():
    jpeg = image_bytes("JPEG")
    assert prepare_inline_image(jpeg, jpeg_only=True) == jpeg
    with pytest.raises(ValueError):
        prepare_inline_image(b"invalid image", jpeg_only=True)
    with pytest.raises(ValueError):
        prepare_inline_image(image_bytes("PNG"), jpeg_only=True)


@pytest.mark.parametrize("status", [301, 302, 307, 401, 403])
def test_vision_rejects_redirects_and_auth_failures(status):
    client = VisionClient.__new__(VisionClient)
    client.auth_error = None
    with pytest.raises(RuntimeError):
        client._check_status("vision", status)
    assert bool(client.auth_error) == (status in {401, 403})


def test_vision_clears_auth_error_on_success():
    client = VisionClient.__new__(VisionClient)
    client.auth_error = "synthetic previous error"
    client._check_status("vision", 200)
    assert client.auth_error is None
