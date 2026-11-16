"""The one-shot library fetch, and the seconds a member's key exists on this server.

The fetch itself is somebody's home server answering fifty questions under a
minute's deadline, which is why it cannot happen in the request the button was
pressed in. Moving it to a worker is the easy half. The hard half is that a
worker needs a credential and a task argument is written to the broker, so the
key travels on the member's own row instead: armed when they press, wiped by
:func:`connections.services.spend_credentials` before the connector is built, and
whatever is left cleared by a ``finally`` that runs however the fetch ended.

So most of what is pinned below is about the row rather than about the library.
The key is gone before anything is dialled — checked from inside the dial itself,
which is the only place that question means anything. A failure leaves a sentence
a member can act on and nothing they cannot. A crash leaves a panel offering the
button again rather than one claiming to be fetching for ever. And a broker that
is out is disarmed rather than left holding a key for as long as it stays out.

The rest of it is about there being two of something there should be one of. One
row can have two runs over it — a member pressing twice, a broker handing a job
back after the worker holding it died — and one credential is what settles which
of them is doing the fetching, because the database hands it to one caller and
tells the other there is nothing there. Everything a losing run must not do is
pinned below, the important one being that it must not clear a row the winner is
still working from.

Nothing here reaches the network. The connector is stubbed, the address guard
with it — a form that resolves names would make a test dial DNS — and TMDB is
made to fail loudly rather than quietly leave this machine.
"""

from datetime import timedelta
from unittest.mock import Mock, patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from django.views.debug import SafeExceptionReporterFilter

from connections import services, tasks
from connections.models import PULL_DEADLINE, MediaServerConnection
from connectors.media_server import Refusal, UnreachableServer
from imports.models import ImportJob
from imports.services import UnreadableExport

AN_ADDRESS = "https://jellyfin.example.org"
A_KEY = "the-members-own-api-key"
THEIR_ACCOUNT = "b3e1f0a24c5d4e6f8091a2b3c4d5e6f7"

A_FILM = {
    "Id": "1111222233334444aaaabbbbccccdddd",
    "Name": "The Matrix",
    "Type": "Movie",
    "ProductionYear": 1999,
    "ProviderIds": {"Tmdb": "603"},
    "UserData": {"Played": True, "IsFavorite": False},
}


def a_server(library=None, **behaviour):
    """Return a stand-in for a member's Jellyfin, answering one library."""
    server = Mock()
    server.whoami.return_value = {"Id": THEIR_ACCOUNT}
    server.library.return_value = [A_FILM] if library is None else library
    server.configure_mock(**behaviour)
    return server


class BackfillTaskTests(TestCase):
    """What the worker does with a connection that has been armed, either way it goes."""

    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("member", password="pass-for-tests")

    def setUp(self):
        self.connection = MediaServerConnection.objects.create(user=self.user)
        services.arm_backfill(self.connection, base_url=AN_ADDRESS, token=A_KEY)

    def row(self):
        return MediaServerConnection.objects.get(pk=self.connection.pk)

    def test_the_key_is_gone_from_the_row_before_the_server_is_dialled(self):
        # The whole point of the column, asked from the one place the answer
        # means anything: inside the call that is about to leave this server. A
        # key still on the row here is a key that outlives a fetch which hangs.
        seen = {}

        def built(base_url, token, **named):
            seen["armed"] = self.row().pull_token
            seen["given"] = token
            return a_server()

        with (
            patch("connections.services.JellyfinConnector", side_effect=built),
            patch("connections.tasks.import_tasks.queue_scan"),
        ):
            tasks.pull_library(self.connection.pk)

        self.assertEqual(seen["given"], A_KEY)
        self.assertEqual(seen["armed"], "")

    def test_a_library_becomes_an_import_and_its_scan_is_queued(self):
        with (
            patch("connections.services.JellyfinConnector", return_value=a_server()),
            patch("connections.tasks.import_tasks.queue_scan") as queued,
        ):
            tasks.pull_library(self.connection.pk)

        job = ImportJob.objects.get()
        self.assertEqual(job.user, self.user)
        self.assertEqual(job.source, "jellyfin")
        queued.assert_called_once_with(job)
        # Nothing is written to the account here: what came back waits on the
        # review page, which is the same road an uploaded file takes.
        self.assertEqual(job.state, ImportJob.SCANNING)

    def test_a_finished_fetch_leaves_nothing_armed_on_the_row(self):
        with (
            patch("connections.services.JellyfinConnector", return_value=a_server()),
            patch("connections.tasks.import_tasks.queue_scan"),
        ):
            tasks.pull_library(self.connection.pk)

        row = self.row()
        self.assertFalse(row.is_pulling)
        self.assertEqual(row.pull_token, "")
        self.assertEqual(row.pull_url, "")
        self.assertEqual(row.pull_error, "")

    def test_a_server_that_cannot_be_read_leaves_a_reason_and_no_credential(self):
        refused = UnreachableServer(Refusal.KEY_REFUSED)

        with patch("connections.services.JellyfinConnector", side_effect=refused):
            tasks.pull_library(self.connection.pk)

        row = self.row()
        # Which of the two things they typed was wrong is the whole of the remedy.
        self.assertIn("Check your key", row.pull_error)
        self.assertFalse(row.is_pulling)
        self.assertEqual(row.pull_token, "")
        self.assertFalse(ImportJob.objects.exists())

    def test_a_library_that_is_not_one_leaves_the_reason_this_server_gave(self):
        # Raised downstream by the import pipeline rather than by the connector:
        # a server that answered, with nothing in it worth reading.
        with patch("connections.services.JellyfinConnector", return_value=a_server(library=[])):
            tasks.pull_library(self.connection.pk)

        row = self.row()
        self.assertNotEqual(row.pull_error, "")
        self.assertFalse(row.is_pulling)
        self.assertFalse(ImportJob.objects.exists())

    def test_a_crash_leaves_a_member_a_button_rather_than_a_panel_that_never_finishes(self):
        # A deploy killing a worker mid-fetch is the real case. Without the
        # ``finally`` the stamp stands for ever, the form stays hidden, and there
        # is nothing on the page a member can do about it.
        with (
            patch("connections.services.JellyfinConnector", side_effect=RuntimeError("gone")),
            self.assertRaises(RuntimeError),
        ):
            tasks.pull_library(self.connection.pk)

        row = self.row()
        self.assertFalse(row.is_pulling)
        self.assertEqual(row.pull_token, "")
        self.assertNotEqual(row.pull_error, "")
        # Whatever the fault said stays in the log. What a member reads is a
        # sentence written for them.
        self.assertNotIn("gone", row.pull_error)

    def test_a_connection_deleted_while_the_job_waited_is_simply_an_answer(self):
        pk = self.connection.pk
        self.connection.delete()

        with patch("connections.services.JellyfinConnector") as connector:
            tasks.pull_library(pk)

        connector.assert_not_called()

    def test_a_connection_deleted_mid_fetch_does_not_replace_what_went_wrong(self):
        # A member watching a fetch that looks stuck presses Disconnect while a
        # worker is genuinely running. Clearing the row afterwards happens in a
        # ``finally``, so anything raised there replaces the reason the fetch
        # actually stopped with a complaint about a row that is not there.
        def dialled(base_url, token, **named):
            MediaServerConnection.objects.filter(pk=self.connection.pk).delete()
            raise UnreachableServer(Refusal.KEY_REFUSED)

        with patch("connections.services.JellyfinConnector", side_effect=dialled):
            tasks.pull_library(self.connection.pk)

        self.assertFalse(MediaServerConnection.objects.filter(pk=self.connection.pk).exists())

    def test_a_second_run_over_the_same_row_fetches_nothing_and_clears_nothing(self):
        # Two runs happen for two ordinary reasons: a member pressing twice, and
        # a broker handing back the copy of a job whose worker was killed. One
        # credential decides which of them is real. What the other must not do is
        # dial, file an import, or disarm the row the first is still working from
        # — a panel that says a fetch finished while it is running is worse than
        # either of the things it is standing in for.
        services.spend_credentials(self.connection)

        with (
            patch("connections.services.JellyfinConnector") as connector,
            patch("connections.tasks.import_tasks.queue_scan") as queued,
        ):
            tasks.pull_library(self.connection.pk)

        connector.assert_not_called()
        queued.assert_not_called()
        self.assertFalse(ImportJob.objects.exists())
        row = self.row()
        self.assertTrue(row.is_pulling)
        self.assertEqual(row.pull_url, AN_ADDRESS)
        self.assertEqual(row.pull_error, "")

    def test_a_killed_worker_is_handed_its_message_back_rather_than_losing_it(self):
        # The one thing that finishes what a run killed between the button and
        # the fetch started: without it the message is acknowledged on arrival
        # and dies with the worker, and the key it never spent stays on the row
        # with nothing left to come and take it.
        self.assertTrue(tasks.pull_library.acks_late)
        self.assertTrue(tasks.pull_library.reject_on_worker_lost)


class QueueingTests(TestCase):
    """What happens to an armed key when there is nothing to hand the job to."""

    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("member", password="pass-for-tests")

    def setUp(self):
        self.connection = MediaServerConnection.objects.create(user=self.user)

    def test_a_broker_that_is_out_disarms_the_connection_instead_of_holding_the_key(self):
        services.arm_backfill(self.connection, base_url=AN_ADDRESS, token=A_KEY)

        with patch("connections.tasks.pull_library.delay", side_effect=OSError("no broker")):
            got_there = tasks.queue_pull(self.connection)

        self.assertFalse(got_there)
        row = MediaServerConnection.objects.get(pk=self.connection.pk)
        self.assertEqual(row.pull_token, "")
        self.assertFalse(row.is_pulling)
        self.assertNotEqual(row.pull_error, "")

    def test_a_working_broker_is_told_the_row_and_nothing_else(self):
        services.arm_backfill(self.connection, base_url=AN_ADDRESS, token=A_KEY)

        with patch("connections.tasks.pull_library.delay") as sent:
            got_there = tasks.queue_pull(self.connection)

        self.assertTrue(got_there)
        # The one assertion this whole design exists for: what travels through
        # the broker is a primary key, and nothing that opens anything.
        sent.assert_called_once_with(self.connection.pk)


class CredentialTests(TestCase):
    """Arming, spending and finishing, read off the row a step at a time."""

    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("member", password="pass-for-tests")

    def setUp(self):
        self.connection = MediaServerConnection.objects.create(user=self.user)

    def test_arming_clears_the_reason_the_last_attempt_stopped(self):
        services.finish_backfill(self.connection, error="Something was wrong last time.")

        services.arm_backfill(self.connection, base_url=AN_ADDRESS, token=A_KEY)

        row = MediaServerConnection.objects.get(pk=self.connection.pk)
        self.assertEqual(row.pull_error, "")
        self.assertTrue(row.is_pulling)

    def test_only_one_of_two_workers_holding_the_same_row_gets_the_key(self):
        # Both loaded the row before either wrote to it, which is exactly what a
        # double press or a redelivered job produces. The database is what
        # settles it: the second is told there is nothing here rather than
        # handed a copy of the same credential and sent off to fetch the same
        # library into a second import.
        services.arm_backfill(self.connection, base_url=AN_ADDRESS, token=A_KEY)
        first = MediaServerConnection.objects.get(pk=self.connection.pk)
        second = MediaServerConnection.objects.get(pk=self.connection.pk)

        self.assertEqual(services.spend_credentials(first)[1], A_KEY)

        with self.assertRaises(services.NothingArmed):
            services.spend_credentials(second)

    def test_spending_hands_back_all_three_and_writes_back_only_the_key(self):
        services.arm_backfill(
            self.connection, base_url=AN_ADDRESS, token=A_KEY, remote_user_id=THEIR_ACCOUNT
        )

        spent = services.spend_credentials(self.connection)

        self.assertEqual(spent, (AN_ADDRESS, A_KEY, THEIR_ACCOUNT))
        row = MediaServerConnection.objects.get(pk=self.connection.pk)
        self.assertEqual(row.pull_token, "")
        # The address and the account are not credentials, and a failure has to
        # be legible about the address it failed at.
        self.assertEqual(row.pull_url, AN_ADDRESS)
        self.assertTrue(row.is_pulling)


class PullViewTests(TestCase):
    """The button, which arms a connection and hands its primary key to a worker."""

    @classmethod
    def setUpTestData(cls):
        # The budget behind this button is counted in the cache, which no test
        # rolls back the way it rolls back the database — and members created in
        # two tests are the same row to it.
        cls.user = get_user_model().objects.create_user("member", password="pass-for-tests")

    def setUp(self):
        self.connection = MediaServerConnection.objects.create(user=self.user)
        self.client.force_login(self.user)

    def press(self, **fields):
        data = {"base_url": AN_ADDRESS, "token": A_KEY, **fields}
        # The address guard resolves names, and a test may not. What it would
        # have judged is pinned in ``connections/tests/test_address.py``.
        with patch("connections.forms.safe_base_url", side_effect=lambda url: url.rstrip("/")):
            return self.client.post(reverse("connection_pull", args=[self.connection.pk]), data)

    def test_pressing_arms_the_row_and_queues_the_fetch_without_dialling(self):
        with (
            patch("connections.views.tasks.queue_pull", return_value=True) as queued,
            patch("connections.services.JellyfinConnector") as connector,
        ):
            response = self.press()

        self.assertEqual(response.status_code, 302)
        connector.assert_not_called()
        row = MediaServerConnection.objects.get(pk=self.connection.pk)
        self.assertEqual(row.pull_token, A_KEY)
        self.assertTrue(row.is_pulling)
        queued.assert_called_once_with(row)

    def test_an_address_this_server_will_not_dial_is_refused_while_they_are_still_looking(self):
        # The one thing the form now judges that it once left to the connector.
        # The refusal is worth a round trip: a minute of silence and a line in a
        # panel is a poor way to learn about a typo.
        refused = UnreachableServer(Refusal.PRIVATE_ADDRESS, host="192.168.1.4")
        with (
            patch("connections.forms.safe_base_url", side_effect=refused),
            patch("connections.views.tasks.queue_pull") as queued,
        ):
            response = self.client.post(
                reverse("connection_pull", args=[self.connection.pk]),
                {"base_url": "https://192.168.1.4", "token": A_KEY},
            )

        # Drawn again rather than redirected, so the complaint stands beside the
        # field that earned it and the address they typed is still in the form.
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "is on a private network")
        self.assertContains(response, "https://192.168.1.4")
        queued.assert_not_called()
        row = MediaServerConnection.objects.get(pk=self.connection.pk)
        self.assertEqual(row.pull_token, "")
        self.assertFalse(row.is_pulling)

    def test_a_refused_form_never_draws_the_key_back_into_the_page(self):
        # The other half of drawing it again: what comes back must not include
        # the key. A settings page left open is a page with that key in its
        # markup for as long as it stays open.
        refused = UnreachableServer(Refusal.PRIVATE_ADDRESS, host="192.168.1.4")
        with patch("connections.forms.safe_base_url", side_effect=refused):
            response = self.client.post(
                reverse("connection_pull", args=[self.connection.pk]),
                {"base_url": "https://192.168.1.4", "token": A_KEY},
            )

        self.assertNotContains(response, A_KEY)

    def test_the_key_is_masked_in_error_reports(self):
        with patch("connections.views.tasks.queue_pull", return_value=True):
            response = self.press()

        reporter = SafeExceptionReporterFilter()
        posted = reporter.get_post_parameters(response.wsgi_request)
        self.assertEqual(posted["token"], reporter.cleansed_substitute)
        self.assertEqual(posted["base_url"], AN_ADDRESS)

    def test_pressing_again_while_one_is_running_is_refused_rather_than_armed_twice(self):
        services.arm_backfill(self.connection, base_url=AN_ADDRESS, token=A_KEY)

        with patch("connections.views.tasks.queue_pull") as queued:
            response = self.press(token="a-second-key")

        self.assertEqual(response.status_code, 302)
        queued.assert_not_called()
        # The first fetch keeps the key it was armed with. Writing a second over
        # it is what leaves two runs racing for one credential.
        self.assertEqual(MediaServerConnection.objects.get(pk=self.connection.pk).pull_token, A_KEY)

    def test_a_fetch_nothing_ever_came_back_from_hands_the_button_over_again(self):
        # A worker killed outright runs no ``finally``, so the stamp stands. What
        # a member has instead is that it stops meaning "wait": past the
        # deadline the panel offers the form and this lets them through.
        services.arm_backfill(self.connection, base_url=AN_ADDRESS, token=A_KEY)
        MediaServerConnection.objects.filter(pk=self.connection.pk).update(
            pull_started_at=timezone.now() - PULL_DEADLINE - timedelta(minutes=1)
        )

        with patch("connections.views.tasks.queue_pull", return_value=True) as queued:
            self.press(token="a-second-key")

        queued.assert_called_once()
        self.assertEqual(
            MediaServerConnection.objects.get(pk=self.connection.pk).pull_token, "a-second-key"
        )

    def test_a_member_who_already_has_an_import_going_is_not_armed_a_second_time(self):
        ImportJob.objects.create(user=self.user, source="jellyfin", total=0)

        with patch("connections.views.tasks.queue_pull") as queued:
            self.press()

        queued.assert_not_called()
        self.assertEqual(MediaServerConnection.objects.get(pk=self.connection.pk).pull_token, "")

    def test_a_broker_that_is_out_says_so_rather_than_leaving_the_panel_stuck(self):
        with patch("connections.tasks.pull_library.delay", side_effect=OSError("no broker")):
            self.press()

        row = MediaServerConnection.objects.get(pk=self.connection.pk)
        self.assertFalse(row.is_pulling)
        self.assertEqual(row.pull_token, "")


class UnreadableAnswerTests(TestCase):
    """The reason an import pipeline gives, which is already one of ours."""

    def test_a_reason_this_server_wrote_reaches_the_row_whole(self):
        user = get_user_model().objects.create_user("member", password="pass-for-tests")
        connection = MediaServerConnection.objects.create(user=user)
        services.arm_backfill(connection, base_url=AN_ADDRESS, token=A_KEY)
        said = "That export holds nothing to import."

        with (
            patch("connections.services.JellyfinConnector", return_value=a_server()),
            patch("connections.services.start", side_effect=UnreadableExport(said)),
        ):
            tasks.pull_library(connection.pk)

        self.assertEqual(MediaServerConnection.objects.get(pk=connection.pk).pull_error, said)
