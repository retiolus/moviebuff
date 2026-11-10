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

The last class is about the shape of the page rather than about any one server.
Nothing in the panel names Jellyfin, and the way to hold it to that is to put a
second kind in the register and check that the page draws it — its own name, its
own switches, its own absence of a fetch — without a line of it having been
written for that kind. A test that only ever ran against one kind would pass just
as happily on a page with the brand written straight into it.
"""

import os
import re
import tempfile
from datetime import timedelta
from pathlib import Path
from unittest import skipIf
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from connections import forms, services, views
from connections.known_services import JELLYFIN, KNOWN, Service, Switch
from connections.models import PULL_DEADLINE, InboxEvent, MediaServerConnection

PANEL = f"{reverse('settings')}?tab=connections"


class PanelTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("member", password="pass-for-tests")

    def setUp(self):
        self.client.force_login(self.user)

    def test_the_connections_panel_renders_before_anything_is_wired_up(self):
        response = self.client.get(PANEL)

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "connections/components/settings_panel.html")

    def test_the_panel_shows_the_address_once_a_server_is_connected(self):
        connection = services.connect(self.user)

        response = self.client.get(PANEL)

        self.assertContains(response, reverse("connection_hook", args=[connection.secret]))

    def test_the_plugin_repository_is_offered_where_this_server_publishes_one(self):
        held = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (held / "manifest.json").write_text("[]", encoding="utf-8")
        services.connect(self.user)

        with override_settings(JELLYFIN_PLUGIN_DIR=held):
            response = self.client.get(PANEL)

        self.assertContains(response, reverse("plugin_manifest"))
        self.assertNotContains(response, "no Jellyfin plugin to offer yet")

    def test_a_server_with_no_plugin_to_offer_says_so_rather_than_a_dead_address(self):
        # The address would answer 404, and an administrator who added it would
        # be left looking for the fault on their own server.
        empty = Path(self.enterContext(tempfile.TemporaryDirectory()))
        services.connect(self.user)

        with override_settings(JELLYFIN_PLUGIN_DIR=empty):
            response = self.client.get(PANEL)

        self.assertNotContains(response, reverse("plugin_manifest"))
        self.assertContains(response, "no Jellyfin plugin to offer yet")

    def test_a_manifest_that_cannot_be_served_is_not_offered_either(self):
        held = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (held / "manifest.json").write_text("{ half copied", encoding="utf-8")
        services.connect(self.user)

        with (
            override_settings(JELLYFIN_PLUGIN_DIR=held),
            self.assertLogs("moviebuff.plugin_release"),
        ):
            response = self.client.get(PANEL)

        self.assertNotContains(response, reverse("plugin_manifest"))

    @skipIf(os.geteuid() == 0, "root reads a directory whatever its mode")
    def test_a_plugin_directory_the_server_may_not_enter_does_not_break_the_page(self):
        held = Path(self.enterContext(tempfile.TemporaryDirectory()))
        locked = held / "locked"
        locked.mkdir(mode=0)
        self.addCleanup(locked.chmod, 0o700)
        services.connect(self.user)

        with (
            override_settings(JELLYFIN_PLUGIN_DIR=locked),
            self.assertLogs("moviebuff.plugin_release"),
        ):
            response = self.client.get(PANEL)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "no Jellyfin plugin to offer yet")

    def test_connecting_makes_one_connection_whose_address_nobody_can_derive(self):
        crowd = [
            get_user_model().objects.create_user(f"member{number}", password="pass-for-tests")
            for number in range(3)
        ]

        self.client.post(reverse("connection_start", args=[JELLYFIN]))
        # Pressed twice, because a member who does not see the panel change will.
        self.client.post(reverse("connection_start", args=[JELLYFIN]))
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

    @classmethod
    def setUpTestData(cls):
        # Counted in the cache, which no test rolls back the way it rolls back
        # the database.
        cls.user = get_user_model().objects.create_user("member", password="pass-for-tests")

    def setUp(self):
        self.connection = services.connect(self.user)
        self.client.force_login(self.user)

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

    @classmethod
    def setUpTestData(cls):
        cls.owner = get_user_model().objects.create_user("owner", password="pass-for-tests")

    def setUp(self):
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

    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("member", password="pass-for-tests")

    def setUp(self):
        self.connection = services.connect(self.user)
        self.client.force_login(self.user)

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


# A kind of server that does not exist, registered for the length of a test. It
# answers for one switch out of the four Jellyfin does and cannot be dialled at
# all, which is exactly what makes it worth having: both of those are things the
# panel has to read off the register rather than assume.
A_SECOND_KIND = Service(
    key="tapedeck",
    name="Tapedeck",
    blurb="Something else entirely.",
    switches=(Switch("record_plays", "What I watch to the end"),),
)


class SeveralKindsTests(TestCase):
    """The panel with more than one kind of server in the register.

    None of this is about Jellyfin, and none of it may be: what is checked here
    is that a kind added to :mod:`connections.known_services` is drawn, offered,
    saved and refused correctly by a page that was never told it existed.
    """

    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("member", password="pass-for-tests")

    def setUp(self):
        self.client.force_login(self.user)

    def test_what_is_not_connected_is_offered_and_what_is_connected_is_not(self):
        services.connect(self.user, service=JELLYFIN)

        with patch.dict(KNOWN, {A_SECOND_KIND.key: A_SECOND_KIND}):
            response = self.client.get(PANEL)

        self.assertContains(response, reverse("connection_start", args=[A_SECOND_KIND.key]))
        # Offering it again would be offering a member a second row the database
        # refuses to write, so the button is simply not there.
        self.assertNotContains(response, reverse("connection_start", args=[JELLYFIN]))

    def test_two_connected_servers_are_each_drawn_under_their_own_name(self):
        first = services.connect(self.user, service=JELLYFIN)
        second = services.connect(self.user, service=A_SECOND_KIND.key)

        with patch.dict(KNOWN, {A_SECOND_KIND.key: A_SECOND_KIND}):
            response = self.client.get(PANEL)

        self.assertContains(response, "Jellyfin")
        self.assertContains(response, "Tapedeck")
        # Each with its own address, which is the one string a member has to
        # carry to the machine it belongs to.
        self.assertContains(response, reverse("connection_hook", args=[first.secret]))
        self.assertContains(response, reverse("connection_hook", args=[second.secret]))

    def test_two_servers_on_one_page_share_no_field_id(self):
        # An id is one namespace for the whole document. Two servers drawing the
        # same form means a label whose `for` points at the other one's field —
        # a member clicks "The address of your server" under the second and the
        # cursor lands in the first.
        first = services.connect(self.user, service=JELLYFIN)
        second = services.connect(self.user, service=A_SECOND_KIND.key)

        with (
            patch.dict(KNOWN, {A_SECOND_KIND.key: A_SECOND_KIND}),
            patch.dict(forms.PULL_FORMS, {A_SECOND_KIND.key: forms.JellyfinPullForm}),
        ):
            page = self.client.get(PANEL).content.decode()

        drawn = re.findall(
            r'id="(id_(?:hook_url|base_url|token|remote_user_id|record_)[^"]*)"', page
        )
        self.assertGreater(len(drawn), 8)
        self.assertEqual(len(drawn), len(set(drawn)))
        self.assertIn(f"id_base_url_{first.pk}", drawn)
        self.assertIn(f"id_base_url_{second.pk}", drawn)

    def test_a_kind_is_drawn_and_saved_only_the_switches_it_answers_for(self):
        connection = services.connect(self.user, service=A_SECOND_KIND.key)
        # Off to begin with, so that a POST turning it on has something to prove.
        MediaServerConnection.objects.filter(pk=connection.pk).update(record_ratings=False)

        with patch.dict(KNOWN, {A_SECOND_KIND.key: A_SECOND_KIND}):
            response = self.client.get(PANEL)
            self.client.post(
                reverse("connection_save", args=[connection.pk]),
                {"record_plays": "on", "record_ratings": "on"},
            )

        self.assertContains(response, 'name="record_plays"')
        # A switch this kind cannot answer for is not drawn, and — the half that
        # matters — a POST naming it anyway sets nothing. The form is built from
        # the register, so a column outside it is not a field and is not read.
        self.assertNotContains(response, 'name="record_ratings"')
        connection.refresh_from_db()
        self.assertTrue(connection.record_plays)
        self.assertFalse(connection.record_ratings)

    def test_a_kind_this_server_cannot_dial_is_offered_no_fetch_at_all(self):
        connection = services.connect(self.user, service=A_SECOND_KIND.key)

        with patch.dict(KNOWN, {A_SECOND_KIND.key: A_SECOND_KIND}):
            response = self.client.get(PANEL)
            refused = self.client.post(
                reverse("connection_pull", args=[connection.pk]),
                {"base_url": "https://tapedeck.example.org", "token": "a-key"},
            )

        self.assertNotContains(response, "Fetch my library")
        # And not merely hidden: a POST made by hand arms nothing, so no address
        # of somebody's choosing is written onto the row for a worker to dial.
        self.assertEqual(refused.status_code, 404)
        connection.refresh_from_db()
        self.assertEqual(connection.pull_token, "")
        self.assertFalse(connection.is_pulling)

    def test_a_kind_this_server_never_heard_of_is_not_a_connection(self):
        # Taken on trust, the kind in the address would put any string at all in
        # the column — a row with a secret behind it that nothing here can
        # describe, dial, or read an event from.
        response = self.client.post(reverse("connection_start", args=["not-a-server"]))

        self.assertEqual(response.status_code, 404)
        self.assertFalse(MediaServerConnection.objects.exists())

    def test_a_connection_whose_kind_was_dropped_still_draws_with_a_way_out(self):
        # A kind taken out of the register between one deploy and the next. The
        # row is still the member's, their server is still calling it, and a
        # panel that raised on it would take the whole settings page down.
        connection = services.connect(self.user, service="gone-from-here")

        response = self.client.get(PANEL)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, reverse("connection_delete", args=[connection.pk]))
        self.assertContains(response, reverse("connection_regenerate", args=[connection.pk]))
