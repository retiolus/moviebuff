"""The nginx site in deploy/ shares only what the application itself answers in ActivityStreams."""

import re
from pathlib import Path

from django.test import RequestFactory, SimpleTestCase

from fedi.utils import wants_activitypub

SITE = Path(__file__).resolve().parents[2] / "deploy" / "nginx" / "moviebuff.conf"

ACCEPTS = [
    "application/activity+json",
    "Application/Activity+JSON",
    "application/activity+json, application/ld+json",
    "application/activity+json; q=0.9",
    'application/ld+json; profile="https://www.w3.org/ns/activitystreams"',
    'application/ld+json;profile="https://www.w3.org/ns/activitystreams"',
    'application/ld+json; profile="https://example.org https://www.w3.org/ns/activitystreams"',
    "text/html, application/activity+json",
    "application/ld+json",
    'application/ld+json; profile="https://www.w3.org/ns/activitystreams/x"',
    "application/activity+jsonx",
    'text/html; x="application/activity+json"',
    'text/html; x="a, application/activity+json"',
    "text/html",
    "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "application/json",
    "application/jrd+json",
    "*/*",
    "",
]


def shipped_accept_rule() -> re.Pattern:
    """Return the regex the shipped site reads Accept with."""
    block = re.search(
        r"map \$http_accept \$moviebuff_ap_accept \{(.*?)\n\}", SITE.read_text(), re.S
    )
    pattern = re.search(r'"~\*(.*)" 1;', block.group(1)).group(1)
    return re.compile(pattern.replace('\\"', '"'), re.IGNORECASE)


class ShippedSiteTests(SimpleTestCase):
    def test_the_site_reads_accept_as_the_application_does(self):
        rule, factory = shipped_accept_rule(), RequestFactory()

        for accept in ACCEPTS:
            with self.subTest(accept=accept):
                asked = factory.get("/", HTTP_ACCEPT=accept)
                self.assertEqual(bool(rule.search(accept)), wants_activitypub(asked))
