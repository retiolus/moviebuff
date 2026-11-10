"""The page policy: what runs is what the server wrote, and nothing else.

A nonce only protects a page whose own scripts all carry it, so the rules here
are as much about the templates as about the header: one inline handler or one
style attribute added later is a feature the policy silently breaks.
"""

import re
from pathlib import Path

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse

HEADER = "Content-Security-Policy"
REPORT_ONLY = "Content-Security-Policy-Report-Only"

NONCE = re.compile(r"'nonce-([^']+)'")
OPENING = re.compile(r"<(script|style)\b([^>]*)>", re.IGNORECASE)
SRC = re.compile(r"\ssrc=")
# Data blocks: the browser runs none of them, so the policy has nothing to say.
DATA_TYPES = re.compile(r'\btype="application/(ld\+)?json"')

TAG = r"<[a-zA-Z][^<>]*?"
FORBIDDEN = {
    "an inline event handler": re.compile(TAG + r"\son[a-z]+\s*=", re.IGNORECASE),
    "a style attribute": re.compile(TAG + r"\sstyle\s*=", re.IGNORECASE),
    "hx-on, which htmx runs through Function": re.compile(r"\bhx-on\b"),
    "a filter in hx-trigger, which htmx runs through Function": re.compile(r'hx-trigger="[^"]*\['),
    "a javascript: address": re.compile(
        r"""(href|src|action|formaction)\s*=\s*["']\s*javascript:""", re.IGNORECASE
    ),
}
OURS_ONLY = ("docs", "jellyfin-plugin", "static", ".venv", "venv", "node_modules")


def our_templates():
    base = Path(settings.BASE_DIR)
    for path in sorted(base.glob("**/templates/**/*.html")):
        if path.relative_to(base).parts[0] not in OURS_ONLY:
            yield path


def nonce_of(response) -> str:
    found = NONCE.search(response[HEADER])
    return found.group(1) if found else ""


class PolicyHeaderTests(TestCase):
    def test_a_page_is_sent_the_policy(self):
        response = self.client.get(reverse("home"))

        policy = response[HEADER]
        for directive in (
            "default-src 'self'",
            "object-src 'none'",
            "base-uri 'self'",
            "form-action 'self'",
            "frame-ancestors 'none'",
            "worker-src 'self'",
            "manifest-src 'self'",
            "connect-src 'self'",
        ):
            self.assertIn(directive, policy)
        nonce = nonce_of(response)
        self.assertIn(f"script-src 'self' 'nonce-{nonce}'", policy)
        self.assertIn(f"style-src 'self' 'nonce-{nonce}'", policy)
        self.assertNotIn("unsafe-inline", policy)
        self.assertNotIn("unsafe-eval", policy)
        self.assertNotIn(REPORT_ONLY, response)

    def test_each_page_draws_a_nonce_of_its_own(self):
        nonces = {nonce_of(self.client.get(reverse("home"))) for _ in range(3)}

        self.assertEqual(len(nonces), 3)
        self.assertNotIn("", nonces)

    @override_settings(CSP_REPORT_ONLY=True)
    def test_report_only_reports_instead_of_enforcing(self):
        response = self.client.get(reverse("home"))

        self.assertNotIn(HEADER, response)
        self.assertIn("object-src 'none'", response[REPORT_ONLY])

    @override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
    def test_json_and_activitypub_answers_go_without(self):
        get_user_model().objects.create_user(username="alice", password="pwd")
        answers = {
            "actor": self.client.get(
                reverse("actor", args=["alice"]), headers={"accept": "application/activity+json"}
            ),
            "nodeinfo": self.client.get(reverse("nodeinfo_2_1")),
            "manifest": self.client.get(reverse("manifest")),
        }

        for name, response in answers.items():
            with self.subTest(name):
                self.assertEqual(response.status_code, 200)
                self.assertNotIn(HEADER, response)
                self.assertNotIn(REPORT_ONLY, response)


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class NoncedPagesTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user(username="alice", password="pwd")

    def assert_every_inline_block_carries_the_nonce(self, response):
        nonce = nonce_of(response)
        html = response.content.decode()
        inline = [
            (tag, attrs)
            for tag, attrs in OPENING.findall(html)
            if not SRC.search(attrs) and not DATA_TYPES.search(attrs)
        ]
        self.assertTrue(inline, "a page with no inline block proves nothing here")
        for tag, attrs in inline:
            with self.subTest(tag=tag, attrs=attrs):
                self.assertIn(f'nonce="{nonce}"', attrs)

    def test_pages_read_signed_out(self):
        for url in (reverse("home"), reverse("offline"), reverse("login")):
            with self.subTest(url):
                self.assert_every_inline_block_carries_the_nonce(self.client.get(url))

    def test_pages_read_signed_in(self):
        self.client.force_login(self.user)
        for url in (
            reverse("home"),
            reverse("notifications"),
            reverse("settings"),
            reverse("actor", args=["alice"]),
        ):
            with self.subTest(url):
                response = self.client.get(url, headers={"accept": "text/html"}, follow=True)
                self.assertEqual(response.status_code, 200)
                self.assert_every_inline_block_carries_the_nonce(response)


class TemplatesStayWithinThePolicyTests(SimpleTestCase):
    def test_no_template_writes_what_the_policy_refuses(self):
        templates = list(our_templates())
        self.assertGreater(len(templates), 100)
        for path in templates:
            text = path.read_text(encoding="utf-8")
            for what, pattern in FORBIDDEN.items():
                with self.subTest(template=str(path), what=what):
                    self.assertIsNone(pattern.search(text), f"{path} writes {what}")

    def test_every_inline_script_and_style_asks_for_the_nonce(self):
        for path in our_templates():
            for tag, attrs in OPENING.findall(path.read_text(encoding="utf-8")):
                if SRC.search(attrs) or DATA_TYPES.search(attrs):
                    continue
                with self.subTest(template=str(path), tag=tag):
                    self.assertIn('nonce="{{ csp_nonce }}"', attrs)
