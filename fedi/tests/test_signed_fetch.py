import pytest
from unittest.mock import patch
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives import serialization

from fedi.utils import signed_get


def _gen_key():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode()


@patch("fedi.utils.requests.get")
def test_signed_get_adds_signature(mock_get, settings):
    settings.FEDI_SIGNED_FETCH_ENABLED = True
    settings.FEDI_SIGNED_FETCH_HOSTS = ["example.com"]
    settings.FEDI_SIGNED_FETCH_KEY_ID = "https://local/actor"
    settings.FEDI_SIGNED_FETCH_PRIVATE_KEY = _gen_key()
    signed_get("https://example.com/x", headers={"Accept": "application/json"})
    assert mock_get.called
    headers = mock_get.call_args[1]["headers"]
    assert headers["Host"] == "example.com"
    assert "Signature" in headers


@patch("fedi.utils.requests.get")
def test_signed_get_disabled(mock_get, settings):
    settings.FEDI_SIGNED_FETCH_ENABLED = False
    signed_get("https://example.com/x")
    headers = mock_get.call_args[1]["headers"]
    assert "Signature" not in headers
