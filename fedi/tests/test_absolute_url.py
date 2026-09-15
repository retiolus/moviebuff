"""Every identifier this server hands out is an absolute https IRI, or none is built.

ActivityStreams 2.0 §3.1 wants dereferenceable absolute ids, and a peer that gets a
relative or plaintext one silently drops the object. So a misconfigured
``ACTIVITYPUB_DOMAIN`` fails loudly at the point an id would be minted, rather than
shipping an address nobody can fetch.
"""

from django.core.exceptions import ImproperlyConfigured
from django.test import SimpleTestCase, override_settings

from fedi.utils import absolute_url


class AbsoluteUrlTests(SimpleTestCase):
    @override_settings(ACTIVITYPUB_DOMAIN="https://example.com")
    def test_absolute_url_join(self):
        self.assertEqual(absolute_url("/foo"), "https://example.com/foo")

    @override_settings(ACTIVITYPUB_DOMAIN="http://example.com")
    def test_absolute_url_rejects_http_scheme(self):
        with self.assertRaises(ImproperlyConfigured):
            absolute_url("/foo")

    @override_settings(ACTIVITYPUB_DOMAIN="example.com")
    def test_absolute_url_requires_scheme(self):
        # A bare host parses as a path with no netloc, so nothing can be
        # assumed about the scheme a peer should dial.
        with self.assertRaises(ImproperlyConfigured):
            absolute_url("/foo")
