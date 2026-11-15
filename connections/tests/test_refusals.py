"""Why a member's server could not be used: one reason per remedy, said in their language.

The connectors raise a reason and never a sentence, so what is pinned here is
both halves: that each way a server fails comes out as its own reason, and that
every reason reaches the member — on the address field, after a press, and on the
panel a worker leaves behind — in the language they read MovieBuff in.
"""

from unittest.mock import Mock, patch

import requests
from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import translation

from connections import services, tasks
from connections.models import MediaServerConnection
from connections.refusals import said
from connections.tests.test_library import _Response, a_connector, answering
from connectors import media_server
from connectors.media_server import Refusal, ServerRefused, UnreachableServer
from users.models import get_or_create_profile

AN_ADDRESS = "https://jellyfin.example.org"
A_HOST = "jellyfin.example.org"
A_KEY = "the-members-own-api-key"
PANEL = reverse("bring_from", args=["jellyfin"])

NAMES_THE_HOST = {
    Refusal.UNKNOWN_NAME,
    Refusal.LOOKUP_TOO_SLOW,
    Refusal.PRIVATE_ADDRESS,
    Refusal.NO_ANSWER,
}


def in_french(user):
    profile = get_or_create_profile(user)
    profile.language = "fr"
    profile.save(update_fields=["language"])


class WordingTests(SimpleTestCase):
    def test_every_reason_is_one_finished_sentence_in_each_language(self):
        for reason in Refusal:
            refusal = UnreachableServer(reason, host=A_HOST, status=502)
            with translation.override("en"):
                english = said(refusal)
            with translation.override("fr"):
                french = said(refusal)
            with self.subTest(reason=reason):
                self.assertNotIn("%(", english)
                self.assertNotEqual(french, english)
                for text in (english, french):
                    if reason in NAMES_THE_HOST:
                        self.assertIn(A_HOST, text)
                    if reason is Refusal.ERROR_STATUS:
                        self.assertIn("502", text)

    def test_the_page_says_key_rather_than_token(self):
        for reason in Refusal:
            with self.subTest(reason=reason):
                self.assertNotIn("token", said(UnreachableServer(reason, host=A_HOST)).lower())


class ConnectorReasonTests(SimpleTestCase):
    """Each way the far side fails, told apart by the connector itself."""

    def test_each_refusing_status_is_the_reason_it_calls_for(self):
        for status, reason in (
            (401, Refusal.KEY_REFUSED),
            (403, Refusal.KEY_REFUSED),
            (302, Refusal.REDIRECTED),
            (404, Refusal.NOT_FOUND),
            (502, Refusal.ERROR_STATUS),
        ):
            patcher, _sent = answering(_Response([b"{}"], status=status))
            with self.subTest(status=status), patcher, self.assertRaises(ServerRefused) as refused:
                a_connector().whoami()
            self.assertEqual((refused.exception.reason, refused.exception.status), (reason, status))

    def test_nothing_answering_names_the_host_it_was_asked_at(self):
        dial = patch.object(
            media_server.dialling, "request", side_effect=requests.ConnectionError("refused")
        )
        with dial, self.assertRaises(UnreachableServer) as refused:
            a_connector().whoami()

        self.assertEqual(
            (refused.exception.reason, refused.exception.host), (Refusal.NO_ANSWER, A_HOST)
        )

    def test_an_answer_that_is_not_json_is_unreadable(self):
        patcher, _sent = answering(_Response([b"<html>Welcome</html>"]))
        with patcher, self.assertRaises(UnreachableServer) as refused:
            a_connector().whoami()

        self.assertEqual(refused.exception.reason, Refusal.UNREADABLE)

    def test_a_code_traded_for_nothing_asks_for_another(self):
        patcher, _sent = answering(_Response([b"{}"]))
        with patcher, self.assertRaises(UnreachableServer) as refused:
            a_connector().claim_quick_connect("a-secret")

        self.assertEqual(refused.exception.reason, Refusal.CODE_NOT_HONOURED)

    def test_an_answer_that_is_not_a_quick_connect_request_is_not_jellyfin(self):
        patcher, _sent = answering(_Response([b'{"Hello": "world"}']))
        with patcher, self.assertRaises(UnreachableServer) as refused:
            a_connector().open_quick_connect()

        self.assertEqual(refused.exception.reason, Refusal.NOT_JELLYFIN)


class PanelReasonTests(TestCase):
    """The reason a worker leaves on the panel, written in the member's language."""

    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("member", password="pass-for-tests")

    def setUp(self):
        self.connection = MediaServerConnection.objects.create(user=self.user)
        services.arm_backfill(self.connection, base_url=AN_ADDRESS, token=A_KEY)

    def left(self):
        return MediaServerConnection.objects.get(pk=self.connection.pk).pull_error

    def test_a_server_nothing_answered_at_is_told_in_french_to_a_french_member(self):
        in_french(self.user)
        refused = UnreachableServer(Refusal.NO_ANSWER, host=A_HOST)
        with patch("connections.services.JellyfinConnector", side_effect=refused):
            tasks.pull_library(self.connection.pk)

        self.assertIn("Rien n'a répondu à jellyfin.example.org", self.left())

    def test_a_key_that_names_no_account_asks_for_the_account(self):
        server = Mock()
        server.whoami.return_value = {}
        with patch("connections.services.JellyfinConnector", return_value=server):
            tasks.pull_library(self.connection.pk)

        self.assertEqual(self.left(), said(UnreachableServer(Refusal.NO_ACCOUNT)))
        server.library.assert_not_called()

    def test_a_kind_of_server_with_no_reader_says_so(self):
        MediaServerConnection.objects.filter(pk=self.connection.pk).update(service="other")
        with patch("connections.services.JellyfinConnector") as built:
            tasks.pull_library(self.connection.pk)

        self.assertEqual(self.left(), said(UnreachableServer(Refusal.UNSUPPORTED_KIND)))
        built.assert_not_called()


class PageReasonTests(TestCase):
    """The reason told while the member is still on the page, in their language."""

    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("member", password="pass-for-tests")
        in_french(cls.user)

    def setUp(self):
        self.connection = services.connect(self.user)
        self.client.force_login(self.user)

    def test_a_refused_code_is_told_in_french_after_the_press(self):
        server = Mock()
        server.open_quick_connect.side_effect = UnreachableServer(Refusal.QUICK_CONNECT_OFF)
        with (
            patch("connections.services.JellyfinConnector", return_value=server),
            patch("connections.forms.safe_base_url", side_effect=lambda url: url),
        ):
            response = self.client.post(
                reverse("connection_pair", args=[self.connection.pk]), {"base_url": AN_ADDRESS}
            )

        self.assertContains(
            self.client.get(response.url), "La connexion rapide est désactivée sur votre Jellyfin"
        )

    def test_a_refused_address_is_told_in_french_beside_its_field(self):
        refused = UnreachableServer(Refusal.PRIVATE_ADDRESS, host="192.168.1.4")
        with patch("connections.forms.safe_base_url", side_effect=refused):
            response = self.client.post(
                reverse("connection_pull", args=[self.connection.pk]),
                {"base_url": "https://192.168.1.4", "token": A_KEY},
            )

        self.assertContains(response, "192.168.1.4 est sur un réseau privé")
