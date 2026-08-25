"""The Connections panel, and the four buttons on it that write.

Everything a member does to their own connection happens through a POST from this
one tab, which makes the tab's own rendering worth pinning: a panel that raised
on an account with no connection, or on one that has never been heard from, would
take the whole settings page down with it.

The rest of this module is about the two things that can go wrong with a
connection rather than with a viewing. The first is the address itself, which is
the entire authentication of the hook and therefore has to be unguessable and has
to be revocable — a member who has pasted it into a support thread needs the old
one to stop being anything at all. The second is ownership. The id in each of
these URLs belongs to somebody, and an unguessable id is not an access control,
so every view that writes is checked from a stranger's session as well as from
the owner's — and each of them answers 404 rather than 403, because a refusal
that admits the row exists has already said more than a stranger is owed.
"""

from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from connections import services, views
from connections.models import PULL_DEADLINE, InboxEvent, MediaServerConnection

PANEL = f"{reverse('settings')}?tab=connections"


class PanelTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("member", password="pass-for-tests")
        self.client.force_login(self.user)

    def test_the_connections_panel_renders_before_anything_is_wired_up(self):
        response = self.client.get(PANEL)

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "connections/components/settings_panel.html")

    def test_the_panel_shows_the_address_once_a_server_is_connected(self):
        connection = services.connect(self.user)

        response = self.client.get(PANEL)

        self.assertContains(response, reverse("connection_hook", args=[connection.secret]))

    def test_connecting_makes_one_connection_whose_address_nobody_can_derive(self):
        crowd = [
            get_user_model().objects.create_user(f"member{number}", password="pass-for-tests")
            for number in range(3)
        ]

        self.client.post(reverse("connection_start"))
        # Pressed twice, because a member who does not see the panel change will.
        self.client.post(reverse("connection_start"))
        for member in crowd:
            services.connect(member)

        mine = MediaServerConnection.objects.filter(user=self.user)
        self.assertEqual(mine.count(), 1)
        # The secret is the whole of the hook's authentication, so it is long
        # enough that guessing it is not a strategy and is made of nothing on the
        # row: four connections opened the same way share no part of it.
        self.assertGreaterEqual(len(mine.get().secret), 32)
        self.assertEqual(MediaServerConnection.objects.values("secret").distinct().count(), 4)

    def test_saving_switches_off_what_the_form_no_longer_carries(self):
        # A switch that is off sends nothing at all. Read from the model instead
        # of from the form, a switch could be turned on and never turned off.
        connection = services.connect(self.user)

        self.client.post(reverse("connection_save", args=[connection.pk]), {"record_plays": "on"})

        connection.refresh_from_db()
        self.assertTrue(connection.record_plays)
        self.assertFalse(connection.record_marks)
        self.assertFalse(connection.record_ratings)
        self.assertFalse(connection.record_favourites)

    def test_changing_the_address_leaves_the_old_one_answering_nobody(self):
        connection = services.connect(self.user)
        old = connection.secret

        self.client.post(reverse("connection_regenerate", args=[connection.pk]))

        connection.refresh_from_db()
        self.assertNotEqual(connection.secret, old)
        gone = self.client.post(
            reverse("connection_hook", args=[old]), data=b"{}", content_type="application/json"
        )
        self.assertEqual(gone.status_code, 404)
        self.assertFalse(InboxEvent.objects.exists())

    def test_disconnecting_takes_the_connection_and_everything_it_sent_with_it(self):
        connection = services.connect(self.user)
        InboxEvent.objects.create(connection=connection, body="{}")

        self.client.post(reverse("connection_delete", args=[connection.pk]))

        self.assertFalse(MediaServerConnection.objects.exists())
        self.assertFalse(InboxEvent.objects.exists())


class BackfillBudgetTests(TestCase):
    """How often one member may send this server out to an address of their choosing."""

    def setUp(self):
        # Counted in the cache, which no test rolls back the way it rolls back
        # the database.
        cache.clear()
        self.user = get_user_model().objects.create_user("member", password="pass-for-tests")
        self.client.force_login(self.user)
        self.connection = services.connect(self.user)

    def ask(self):
        # The address guard resolves names and a test may not, so what the form
        # would have made of the address stands in for it.
        with patch("connections.forms.safe_base_url", side_effect=lambda url: url):
            return self.client.post(
                reverse("connection_pull", args=[self.connection.pk]),
                {"base_url": "https://jellyfin.example.org", "token": "a-key"},
            )

    def test_a_member_asking_over_and_over_is_held_off(self):
        # By far the most expensive thing under this prefix: each press sends a
        # worker at an address the member chose, up to fifty times, and holds it
        # there for up to a minute. A fetch already running refuses the next
        # press by itself, so what is asked here is the case that guard cannot
        # answer — each fetch finishing before the next press, which is a member
        # with a key bound to a macro rather than one with several tabs open.
        # The guard against a second import is no help either: it is checked
        # before the job exists, so a burst clears it too.
        def queued_and_finished(connection):
            services.finish_backfill(connection)
            return True

        with (
            patch("connections.views.tasks.queue_pull", side_effect=queued_and_finished) as queued,
            patch("connections.views.unfinished_job", return_value=None),
        ):
            for _spent in range(views.PULL_RATELIMIT + 2):
                self.ask()

        self.assertEqual(queued.call_count, views.PULL_RATELIMIT)


class OwnershipTests(TestCase):
    """One test per view that writes, each of them from somebody else's session."""

    def setUp(self):
        self.owner = get_user_model().objects.create_user("owner", password="pass-for-tests")
        self.connection = services.connect(self.owner)
        self.stranger = get_user_model().objects.create_user("stranger", password="pass-for-tests")
        self.client.force_login(self.stranger)

    def test_a_stranger_cannot_change_what_this_connection_may_write(self):
        response = self.client.post(
            reverse("connection_save", args=[self.connection.pk]), {"record_plays": "on"}
        )

        self.assertEqual(response.status_code, 404)
        self.connection.refresh_from_db()
        self.assertTrue(self.connection.record_marks)

    def test_a_stranger_cannot_change_the_address(self):
        # The one that would matter most: rotating somebody else's secret is a
        # way of silencing their media server without ever touching their account.
        secret = self.connection.secret

        response = self.client.post(reverse("connection_regenerate", args=[self.connection.pk]))

        self.assertEqual(response.status_code, 404)
        self.connection.refresh_from_db()
        self.assertEqual(self.connection.secret, secret)

    def test_a_stranger_cannot_disconnect_it(self):
        response = self.client.post(reverse("connection_delete", args=[self.connection.pk]))

        self.assertEqual(response.status_code, 404)
        self.assertTrue(MediaServerConnection.objects.filter(pk=self.connection.pk).exists())

    def test_a_stranger_cannot_arm_this_connection_for_a_backfill(self):
        # Worse than it was when the fetch happened in the request. Arming writes
        # an address and a key onto somebody else's row, and the library that
        # came back would be filed on its owner rather than on whoever asked —
        # a stranger could hand a member an import they never asked for.
        with (
            patch("connections.views.tasks.queue_pull") as queued,
            patch("connections.forms.safe_base_url", side_effect=lambda url: url),
        ):
            response = self.client.post(
                reverse("connection_pull", args=[self.connection.pk]),
                {"base_url": "https://jellyfin.example.org", "token": "a-key"},
            )

        self.assertEqual(response.status_code, 404)
        queued.assert_not_called()
        self.connection.refresh_from_db()
        self.assertEqual(self.connection.pull_token, "")
        self.assertFalse(self.connection.is_pulling)


class FetchingPanelTests(TestCase):
    """What the panel says while a library is on its way, and after one stopped.

    The member is not in front of this when it matters. They pressed a button,
    the page came back, and the fetch ends in a worker minutes later with nothing
    to say it to — so the panel is where both answers have to live: that one is
    running, and why the last one is not.
    """

    def setUp(self):
        self.user = get_user_model().objects.create_user("member", password="pass-for-tests")
        self.client.force_login(self.user)
        self.connection = services.connect(self.user)

    def test_a_running_fetch_is_said_and_the_form_is_not_offered_again(self):
        services.arm_backfill(
            self.connection, base_url="https://jellyfin.example.org", token="a-key"
        )

        response = self.client.get(PANEL)

        self.assertContains(response, "being fetched")
        # Offering it again would arm a second key over the first, and answers
        # nothing a member is actually asking at that point.
        self.assertNotContains(response, "Fetch my library")

    def test_the_reason_the_last_attempt_stopped_is_on_the_panel_with_the_form(self):
        services.finish_backfill(
            self.connection, error="Your media server refused that access token."
        )

        response = self.client.get(PANEL)

        self.assertContains(response, "refused that access token")
        self.assertContains(response, "Fetch my library")

    def test_a_connection_nobody_has_asked_anything_of_shows_only_the_form(self):
        response = self.client.get(PANEL)

        self.assertContains(response, "Fetch my library")
        self.assertNotContains(response, "being fetched")

    def test_a_running_fetch_is_not_said_to_have_finished_with_the_key(self):
        # The key is on the row until a worker picks the job up, which is after
        # this page has been drawn. A panel telling a member it is already gone
        # states as done the one thing that has not happened yet.
        services.arm_backfill(
            self.connection, base_url="https://jellyfin.example.org", token="a-key"
        )

        response = self.client.get(PANEL)

        self.assertNotContains(response, "was wiped")
        self.assertNotContains(response, "a-key")

    def test_a_fetch_nothing_ever_came_back_from_says_so_and_offers_the_form(self):
        # A worker killed outright clears nothing, and nothing in this project
        # sweeps a table on a schedule — so without a stamp that expires, this
        # member reads "being fetched" for the rest of the account's life with
        # no button anywhere on the page.
        services.arm_backfill(
            self.connection, base_url="https://jellyfin.example.org", token="a-key"
        )
        MediaServerConnection.objects.filter(pk=self.connection.pk).update(
            pull_started_at=timezone.now() - PULL_DEADLINE - timedelta(minutes=1)
        )

        response = self.client.get(PANEL)

        self.assertContains(response, "never finished")
        self.assertContains(response, "Fetch my library")
        self.assertNotContains(response, "being fetched")
