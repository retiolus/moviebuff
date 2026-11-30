"""The referrer policy is Django's to send, and it has to keep arriving.

Django's SecurityMiddleware sets it from ``SECURE_REFERRER_POLICY``: one writer of the header.
"""

from django.test import TestCase, override_settings
from django.urls import reverse


class ReferrerPolicyTests(TestCase):
    def test_page_carries_the_referrer_policy(self):
        self.assertEqual(
            self.client.get(reverse("home"))["Referrer-Policy"],
            "same-origin",
        )

    @override_settings(SECURE_SSL_REDIRECT=True)
    def test_short_circuited_response_carries_it_too(self):
        """A response answered on the way down, such as the HTTPS redirect, gets it too."""
        response = self.client.get(reverse("home"))

        self.assertEqual(response.status_code, 301)
        self.assertEqual(response["Referrer-Policy"], "same-origin")
