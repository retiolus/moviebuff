import pytest
from django.core.exceptions import ImproperlyConfigured
from django.test import override_settings

from fedi.utils import absolute_url


@override_settings(ACTIVITYPUB_DOMAIN="https://example.com")
def test_absolute_url_join():
    assert absolute_url("/foo") == "https://example.com/foo"


@override_settings(ACTIVITYPUB_DOMAIN="http://example.com")
def test_absolute_url_rejects_http_scheme():
    with pytest.raises(ImproperlyConfigured):
        absolute_url("/foo")


@override_settings(ACTIVITYPUB_DOMAIN="example.com")
def test_absolute_url_requires_scheme():
    with pytest.raises(ImproperlyConfigured):
        absolute_url("/foo")

