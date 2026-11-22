"""Pairing with a code: the road for members who are not Jellyfin administrators.

Their server is asked first: a one-shot trade cannot tell "not yet" from "expired".
"""

from datetime import timedelta
from unittest.mock import Mock, patch

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone

from connections import services, tasks
from connections.models import CODE_DEADLINE, MediaServerConnection
from connectors import jellyfin_connector
from connectors.jellyfin_connector import JellyfinConnector
from connectors.media_server import Refusal, ServerRefused, UnreachableServer
from imports.models import ImportJob

from .test_backfill import A_FILM, AN_ADDRESS, THEIR_ACCOUNT

PANEL = reverse("bring_from", args=["jellyfin"])
A_CODE = "K7M2Q9"
A_SECRET = "a1b2c3d4e5f60718293a4b5c6d7e8f90"
A_TOKEN = "0f9e8d7c6b5a493827160f5e4d3c2b1a"


def a_server(**behaviour):
    server = Mock()
    server.base_url = AN_ADDRESS
    server.open_quick_connect.return_value = {"Code": A_CODE, "Secret": A_SECRET}
    server.quick_connect_state.return_value = {"Authenticated": True}
    server.claim_quick_connect.return_value = (A_TOKEN, THEIR_ACCOUNT)
    server.whoami.return_value = {"Id": THEIR_ACCOUNT}
    server.library.return_value = [A_FILM]
    server.configure_mock(**behaviour)
    return server


class WhoIsCallingTests(SimpleTestCase):
    """What this server says about itself, which Quick Connect refuses to do without."""

    def a_connector(self, token="", **named):
        with patch.object(
            jellyfin_connector, "checked_base_url", return_value=(AN_ADDRESS, ["93.184.216.34"])
        ):
            return JellyfinConnector(AN_ADDRESS, token, **named)

    def test_every_call_says_who_is_asking_and_from_where(self):
        # The server refuses a Quick Connect request unless all four fields are present and
        # non-empty.
        connector = self.a_connector(device="moviebuff.example", device_id="abc123")
        said = connector._authorization()

        for field in ("Client=", "Device=", "DeviceId=", "Version="):
            self.assertIn(field, said)
        self.assertIn('Device="moviebuff.example"', said)
        self.assertIn('DeviceId="abc123"', said)

    def test_no_token_is_said_rather_than_an_empty_one(self):
        # An empty token is a claim to be authenticated: the two calls that open a pairing send
        # none.
        self.assertNotIn("Token=", self.a_connector()._authorization())
        self.assertIn(f'Token="{A_TOKEN}"', self.a_connector(A_TOKEN)._authorization())

    def test_a_token_cannot_end_the_string_it_is_quoted_inside(self):
        # A token carrying a quote or line ending would be the rest of the header, not a value.
        said = self.a_connector('x", Token="other\r\nX-Anything: 1')._authorization()

        self.assertNotIn("\r", said)
        self.assertNotIn("\n", said)
        self.assertEqual(said.count('Token="'), 1)


class AskingForACodeTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("member", password="pass-for-tests")

    def setUp(self):
        self.connection = services.connect(self.user)
        self.client.force_login(self.user)

    def ask(self, server=None):
        # Names do not resolve in a test: the form's judged address stands in.
        with (
            patch("connections.services.JellyfinConnector", return_value=server or a_server()),
            patch("connections.forms.safe_base_url", side_effect=lambda url: url),
        ):
            return self.client.post(
                reverse("connection_pair", args=[self.connection.pk]),
                {"base_url": AN_ADDRESS},
            )

    def row(self):
        return MediaServerConnection.objects.get(pk=self.connection.pk)

    def test_the_code_is_shown_and_the_secret_behind_it_is_not(self):
        self.ask()

        page = self.client.get(PANEL).content.decode()
        self.assertIn(A_CODE, page)
        # The code is read aloud and opens nothing; the secret has no business on a page.
        self.assertNotIn(A_SECRET, page)
        self.assertEqual(self.row().pull_secret, A_SECRET)

    def test_a_server_with_quick_connect_switched_off_says_what_to_ask_for(self):
        # The one refusal a member can act on without being an administrator.
        refused = a_server(
            open_quick_connect=Mock(side_effect=UnreachableServer(Refusal.QUICK_CONNECT_OFF))
        )

        response = self.ask(refused)

        self.assertContains(self.client.get(response.url), "Quick Connect is off")
        self.assertEqual(self.row().pull_code, "")

    def test_a_code_older_than_the_far_side_keeps_it_is_not_shown(self):
        # Their clock, not ours: Jellyfin forgets a request after ten minutes.
        self.ask()
        MediaServerConnection.objects.filter(pk=self.connection.pk).update(
            pull_code_at=timezone.now() - CODE_DEADLINE - timedelta(minutes=1)
        )

        page = self.client.get(PANEL).content.decode()

        self.assertNotIn(A_CODE, page)
        self.assertIn("Ask my server for a code", page)


class ApprovingTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("member", password="pass-for-tests")

    def setUp(self):
        self.client.force_login(self.user)
        self.connection = services.connect(self.user)
        with patch("connections.services.JellyfinConnector", return_value=a_server()):
            services.open_pairing(self.connection, base_url=AN_ADDRESS)

    def row(self):
        return MediaServerConnection.objects.get(pk=self.connection.pk)

    def claim(self, server=None):
        with (
            patch("connections.services.JellyfinConnector", return_value=server or a_server()),
            patch("connections.views.tasks.queue_pull", return_value=True) as queued,
        ):
            response = self.client.post(reverse("connection_claim", args=[self.connection.pk]))
        return response, queued

    def test_a_code_nobody_has_approved_yet_fetches_nothing_and_says_so(self):
        waiting = a_server(quick_connect_state=Mock(return_value={"Authenticated": False}))

        response, queued = self.claim(waiting)

        queued.assert_not_called()
        self.assertContains(self.client.get(response.url), "has not been told yet")
        # Still there to be approved: pressing early must not cost the code.
        self.assertEqual(self.row().pull_secret, A_SECRET)

    def test_a_code_the_far_side_has_forgotten_is_dropped_and_another_offered(self):
        lapsed = a_server(quick_connect_state=Mock(return_value=None))

        response, queued = self.claim(lapsed)

        queued.assert_not_called()
        page = self.client.get(response.url).content.decode()
        self.assertIn("has run out", page)
        self.assertIn("Ask my server for a code", page)
        self.assertEqual(self.row().pull_secret, "")

    def test_an_approved_code_starts_a_fetch_without_a_token_touching_the_row(self):
        # What waits on the row is a secret that opens nothing until approved from inside their
        # server.
        response, queued = self.claim()

        queued.assert_called_once()
        self.assertTrue(self.row().is_pulling)
        self.assertEqual(self.row().pull_token, "")
        self.assertEqual(self.row().pull_secret, A_SECRET)
        self.assertContains(self.client.get(response.url), "being fetched")


class SpendingTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("member", password="pass-for-tests")

    def setUp(self):
        self.connection = MediaServerConnection.objects.create(user=self.user)
        with patch("connections.services.JellyfinConnector", return_value=a_server()):
            services.open_pairing(self.connection, base_url=AN_ADDRESS)
        services.arm_fetch(self.connection)

    def row(self):
        return MediaServerConnection.objects.get(pk=self.connection.pk)

    def test_the_library_is_fetched_and_the_way_in_is_handed_back(self):
        # A Quick Connect token is a session this server opened: left alone it stays in their device
        # list.
        server = a_server()
        with (
            patch("connections.services.JellyfinConnector", return_value=server),
            patch("connections.tasks.import_tasks.queue_scan"),
        ):
            tasks.pull_library(self.connection.pk)

        server.claim_quick_connect.assert_called_once_with(A_SECRET)
        server.library.assert_called_once_with(THEIR_ACCOUNT)
        server.sign_out.assert_called_once()
        self.assertEqual(ImportJob.objects.get().source, "jellyfin")
        self.assertEqual(self.row().pull_secret, "")

    def test_a_fetch_that_fails_still_hands_the_way_in_back(self):
        server = a_server(library=Mock(side_effect=UnreachableServer(Refusal.NO_ANSWER)))
        with patch("connections.services.JellyfinConnector", return_value=server):
            tasks.pull_library(self.connection.pk)

        server.sign_out.assert_called_once()
        self.assertFalse(ImportJob.objects.exists())

    def test_only_one_of_two_runs_over_the_same_code_can_spend_it(self):
        # Two runs (double press, redelivered job): the server refuses the second trade, so the
        # loser must not report a failure.
        taken = services.spend_pairing(self.connection)

        self.assertEqual(taken, (AN_ADDRESS, A_SECRET))
        with self.assertRaises(services.NothingArmed):
            services.spend_pairing(self.row())

    def test_a_key_typed_in_abandons_a_code_still_standing(self):
        # A secret is read before a key: a leftover code would override what the member just typed,
        # perhaps another account.
        services.arm_backfill(self.connection, base_url=AN_ADDRESS, token="a-typed-key")

        self.assertEqual(self.row().pull_secret, "")
        self.assertEqual(self.row().pull_code, "")
        self.assertEqual(self.row().pull_token, "a-typed-key")


class PairingOwnershipTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = get_user_model().objects.create_user("owner", password="pass-for-tests")

    def setUp(self):
        self.connection = services.connect(self.owner)
        with patch("connections.services.JellyfinConnector", return_value=a_server()):
            services.open_pairing(self.connection, base_url=AN_ADDRESS)
        self.stranger = get_user_model().objects.create_user("stranger", password="pass-for-tests")
        self.client.force_login(self.stranger)

    def test_a_stranger_cannot_point_this_connection_at_an_address(self):
        with patch("connections.services.JellyfinConnector") as dialled:
            response = self.client.post(
                reverse("connection_pair", args=[self.connection.pk]),
                {"base_url": "https://somewhere.example.org"},
            )

        self.assertEqual(response.status_code, 404)
        dialled.assert_not_called()

    def test_a_stranger_cannot_spend_somebody_elses_code(self):
        with (
            patch("connections.services.JellyfinConnector", return_value=a_server()),
            patch("connections.views.tasks.queue_pull") as queued,
        ):
            response = self.client.post(reverse("connection_claim", args=[self.connection.pk]))

        self.assertEqual(response.status_code, 404)
        queued.assert_not_called()
        self.assertFalse(ImportJob.objects.exists())

    def test_a_stranger_cannot_drop_somebody_elses_code(self):
        response = self.client.post(reverse("connection_unpair", args=[self.connection.pk]))

        self.assertEqual(response.status_code, 404)
        self.assertEqual(
            MediaServerConnection.objects.get(pk=self.connection.pk).pull_secret, A_SECRET
        )


class RefusalTests(SimpleTestCase):
    def a_connector(self):
        with patch.object(
            jellyfin_connector, "checked_base_url", return_value=(AN_ADDRESS, ["93.184.216.34"])
        ):
            return JellyfinConnector(AN_ADDRESS)

    def refusing(self, status):
        return patch.object(JellyfinConnector, "_call", side_effect=ServerRefused(status))

    def test_quick_connect_switched_off_is_told_apart_from_a_server_too_old(self):
        with self.refusing(401), self.assertRaises(UnreachableServer) as off:
            self.a_connector().open_quick_connect()
        with self.refusing(404), self.assertRaises(UnreachableServer) as old:
            self.a_connector().open_quick_connect()

        # Two remedies: a setting is turned back on, or a token is used instead.
        self.assertEqual(off.exception.reason, Refusal.QUICK_CONNECT_OFF)
        self.assertEqual(old.exception.reason, Refusal.TOO_OLD)

    def test_a_code_the_server_has_forgotten_is_an_answer_rather_than_a_failure(self):
        with self.refusing(404):
            self.assertIsNone(self.a_connector().quick_connect_state(A_SECRET))
