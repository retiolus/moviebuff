"""Every identifier this server hands out is an absolute https IRI, or none is built.

A peer silently drops a relative or plaintext id: a bad domain setting must fail at minting.
"""

from django.core.exceptions import ImproperlyConfigured
from django.test import SimpleTestCase, override_settings

from fedi.utils import absolute_url


class AbsoluteUrlTests(SimpleTestCase):
    @override_settings(ACTIVITYPUB_DOMAIN="https://example.com")
    def test_absolute_url_join(self):
        self.assertEqual(absolute_url("/foo"), "https://example.com/foo")

    def test_absolute_url_requires_the_https_scheme(self):
        # A bare host parses as a path with no netloc: nothing can be assumed about its scheme.
        for domain in ("http://example.com", "example.com"):
            with self.subTest(domain=domain), override_settings(ACTIVITYPUB_DOMAIN=domain):
                with self.assertRaises(ImproperlyConfigured):
                    absolute_url("/foo")
