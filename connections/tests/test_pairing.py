"""Pairing with a code, which is the road for everybody who is not an administrator.

Every other way into a member's library needs a key, and on Jellyfin a key is made
on a dashboard a plain account cannot open. Somebody watching on a friend's server
has no way to make one and no way to be handed one that is theirs alone — so
without this, the whole of the backfill was written for the minority of members
who happen to run their own server. That is what these tests are pinning: not a
convenience, but the difference between a feature most people can use and one most
people cannot.

The exchange has three answers and each has a different remedy, which is why the
question is put to the member's server rather than guessed from a trade that
failed. Not approved yet means press again; run out means ask for another;
approved means the fetch is on its way. A trade cannot tell the first two apart
and is one-shot besides, so asking first is not politeness — it is the only way
to answer a member correctly.

What the rest of it is about is the credential. A secret waits on the row for the
minutes a member spends walking to another machine, and it opens nothing until
they have approved it from inside their own server; the token it becomes is
claimed by the worker about to spend it and is never written down here at all.
And because the token is a session this server opened rather than a key the
member made, it is handed back when the import is over instead of being left
standing in their device list.

Nothing here reaches the network.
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
from connectors.media_server import ServerRefused, UnreachableServer
from imports.models import ImportJob

from .test_backfill import A_FILM, AN_ADDRESS, THEIR_ACCOUNT

PANEL = f"{reverse('settings')}?tab=connections"
A_CODE = "K7M2Q9"
A_SECRET = "a1b2c3d4e5f60718293a4b5c6d7e8f90"
A_TOKEN = "0f9e8d7c6b5a493827160f5e4d3c2b1a"


def a_server(**behaviour):
    """A stand-in for the member's Jellyfin, answering the whole exchange."""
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
        # Not decoration: the server refuses to open a Quick Connect request
        # unless all four are there and none is empty, and the first three are
        # what the member reads on the screen where they approve it.
        connector = self.a_connector(device="moviebuff.example", device_id="abc123")
        said = connector._authorization()

        for field in ("Client=", "Device=", "DeviceId=", "Version="):
            self.assertIn(field, said)
        self.assertIn('Device="moviebuff.example"', said)
        self.assertIn('DeviceId="abc123"', said)

    def test_no_token_is_said_rather_than_an_empty_one(self):
        # An empty token is a claim to be authenticated, and a server would be
        # right to refuse it. The two calls that open a pairing have none.
        self.assertNotIn("Token=", self.a_connector()._authorization())
        self.assertIn(f'Token="{A_TOKEN}"', self.a_connector(A_TOKEN)._authorization())

    def test_a_token_cannot_end_the_string_it_is_quoted_inside(self):
        # The token is typed in by a member, and it goes into a header made of
        # quoted values. One carrying a quote or a line ending would not be a
        # value at all — it would be the rest of the header.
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
        # The address guard resolves names and a test may not, so what the form
        # would have made of the address stands in for it.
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
        # The code is meant to be read aloud and opens nothing. The secret is the
        # thing that can be traded for a way in, and it has no business on a page.
        self.assertNotIn(A_SECRET, page)
        self.assertEqual(self.row().pull_secret, A_SECRET)

    def test_a_server_with_quick_connect_switched_off_says_what_to_ask_for(self):
        # The one refusal a member can act on without being an administrator:
        # somebody else has to turn it back on, and they have to know that.
        refused = a_server(
            open_quick_connect=Mock(
                side_effect=UnreachableServer(
                    "Your media server has Quick Connect switched off. Whoever administers it "
                    "turns it back on under Dashboard, then General."
                )
            )
        )

        response = self.ask(refused)

        self.assertContains(self.client.get(response.url), "Quick Connect switched off")
        self.assertEqual(self.row().pull_code, "")

    def test_a_code_older_than_the_far_side_keeps_it_is_not_shown(self):
        # Their clock, not ours: Jellyfin forgets a request ten minutes on, so a
        # panel still showing the code at eleven sends somebody to another
        # machine to type something that is already refused.
        self.ask()
        MediaServerConnection.objects.filter(pk=self.connection.pk).update(
            pull_code_at=timezone.now() - CODE_DEADLINE - timedelta(minutes=1)
        )

        page = self.client.get(PANEL).content.decode()

        self.assertNotIn(A_CODE, page)
        self.assertIn("Ask my server for a code", page)


class ApprovingTests(TestCase):
    """Three answers to one question, and the fetch that follows only one of them."""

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
        # The whole gain of this road over a typed key: what waits on the row is
        # a secret that opens nothing until the member has said so from inside
        # their own server, and the token it becomes is claimed by the worker
        # about to spend it.
        response, queued = self.claim()

        queued.assert_called_once()
        self.assertTrue(self.row().is_pulling)
        self.assertEqual(self.row().pull_token, "")
        self.assertEqual(self.row().pull_secret, A_SECRET)
        self.assertContains(self.client.get(response.url), "being fetched")


class SpendingTests(TestCase):
    """What the worker does with an approved code, and what it leaves behind."""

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
        # A token taken this way is a session this server opened, not a key the
        # member made. Left alone it goes on standing in their device list for a
        # fetch that is over.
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
        server = a_server(library=Mock(side_effect=UnreachableServer("It stopped.")))
        with patch("connections.services.JellyfinConnector", return_value=server):
            tasks.pull_library(self.connection.pk)

        server.sign_out.assert_called_once()
        self.assertFalse(ImportJob.objects.exists())

    def test_only_one_of_two_runs_over_the_same_code_can_spend_it(self):
        # Two runs happen for two ordinary reasons — a member pressing twice, a
        # broker handing back the copy of a job whose worker died. The server
        # hands the token to whichever trades first and refuses the other
        # outright, so the loser would report a failure while the winner ran.
        taken = services.spend_pairing(self.connection)

        self.assertEqual(taken, (AN_ADDRESS, A_SECRET))
        with self.assertRaises(services.NothingArmed):
            services.spend_pairing(self.row())

    def test_a_key_typed_in_abandons_a_code_still_standing(self):
        # The fetch looks for a secret before it looks for a key. One left here
        # would have it quietly ignore what the member just typed in favour of a
        # code they gave up on — another account entirely, where the two are not
        # the same person.
        services.arm_backfill(self.connection, base_url=AN_ADDRESS, token="a-typed-key")

        self.assertEqual(self.row().pull_secret, "")
        self.assertEqual(self.row().pull_code, "")
        self.assertEqual(self.row().pull_token, "a-typed-key")


class PairingOwnershipTests(TestCase):
    """Each of the three new buttons, pressed from somebody else's session."""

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
    """Which refusals from a member's server are worth a sentence of their own."""

    def a_connector(self):
        with patch.object(
            jellyfin_connector, "checked_base_url", return_value=(AN_ADDRESS, ["93.184.216.34"])
        ):
            return JellyfinConnector(AN_ADDRESS)

    def refusing(self, status):
        return patch.object(JellyfinConnector, "_call", side_effect=ServerRefused("no", status))

    def test_quick_connect_switched_off_is_told_apart_from_a_server_too_old(self):
        with self.refusing(401), self.assertRaises(UnreachableServer) as off:
            self.a_connector().open_quick_connect()
        with self.refusing(404), self.assertRaises(UnreachableServer) as old:
            self.a_connector().open_quick_connect()

        # Two different remedies: somebody turns a setting back on, or nobody can
        # do anything and the member uses a token instead.
        self.assertIn("switched off", str(off.exception))
        self.assertIn("too old", str(old.exception))

    def test_a_code_the_server_has_forgotten_is_an_answer_rather_than_a_failure(self):
        with self.refusing(404):
            self.assertIsNone(self.a_connector().quick_connect_state(A_SECRET))
