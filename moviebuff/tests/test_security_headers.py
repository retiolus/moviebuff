"""The referrer policy is Django's to send, and it has to keep arriving.

The project used to carry a middleware of its own whose whole body was
`setdefault("Referrer-Policy", "same-origin")` — the value Django's own
`SecurityMiddleware` already sets from `SECURE_REFERRER_POLICY`, whose default
is that same string. Two writers of one header is one too many, so ours went;
what follows is what has to stay true for that removal to have cost nothing.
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
        """A response the chain never reached the bottom of gets it as well.

        Ours sat last in MIDDLEWARE, so anything answered on the way down —
        the redirect production sends a request made in the clear, here — went
        out without it. Django's sits first, and sees every response there is.
        """
        response = self.client.get(reverse("home"))

        self.assertEqual(response.status_code, 301)
        self.assertEqual(response["Referrer-Policy"], "same-origin")
