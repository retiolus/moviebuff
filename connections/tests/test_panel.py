"""The Connections tab, a service page, and the buttons that write: ownership is checked from a
stranger's session (404, not 403).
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

from connections import services, views
from connections.known_services import JELLYFIN, KNOWN, Service, Switch
from connections.models import PULL_DEADLINE, InboxEvent, MediaServerConnection
from imports.models import ImportJob

PANEL = f"{reverse('settings')}?tab=connections"
PAGE = reverse("bring_from", args=[JELLYFIN])


def heard_from(connection):
    MediaServerConnection.objects.filter(pk=connection.pk).update(remote_user_name="kaonashi")
    connection.refresh_from_db()
    return connection


class PanelTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("member", password="pass-for-tests")

    def setUp(self):
        self.client.force_login(self.user)

    def test_the_connections_tab_and_page_render_before_anything_is_wired_up(self):
        tab = self.client.get(PANEL)
        page = self.client.get(PAGE)

        self.assertEqual(tab.status_code, 200)
        self.assertTemplateUsed(tab, "connections/components/settings_panel.html")
        self.assertContains(tab, PAGE)
        self.assertEqual(page.status_code, 200)
        # The first gesture makes the connection: nothing is written by looking.
        self.assertContains(page, reverse("connection_start", args=[JELLYFIN]))
        self.assertFalse(MediaServerConnection.objects.exists())

    def test_the_address_and_the_way_out_wait_until_the_server_has_spoken(self):
        # Asking for a code makes the connection; nothing is linked yet.
        connection = services.connect(self.user)
        hook = reverse("connection_hook", args=[connection.secret])
        leave = reverse("connection_delete", args=[connection.pk])

        waiting = self.client.get(PAGE)
        heard_from(connection)
        linked = self.client.get(PAGE)

        self.assertNotContains(waiting, hook)
        self.assertNotContains(waiting, leave)
        self.assertContains(linked, hook)
        self.assertContains(linked, leave)

    def test_a_server_heard_from_is_said_to_be_linked_with_its_account_and_its_name(self):
        connection = services.connect(self.user)
        self.assertNotContains(self.client.get(PAGE), "kaonashi")

        heard_from(connection)
        MediaServerConnection.objects.filter(pk=connection.pk).update(
            browse_url="https://jellyfin.example.org/web/"
        )
        response = self.client.get(PAGE)
        tab = self.client.get(PANEL)

        self.assertContains(response, "kaonashi · jellyfin.example.org")
        self.assertContains(tab, "jellyfin.example.org")
        self.assertContains(response, 'name="record_plays"')
        # A server reinstalled or replaced is linked again without disconnecting.
        self.assertContains(response, reverse("connection_bind", args=[connection.pk]))

    def test_the_plugin_repository_is_offered_where_this_server_publishes_one(self):
        held = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (held / "manifest.json").write_text("[]", encoding="utf-8")
        services.connect(self.user)

        with override_settings(JELLYFIN_PLUGIN_DIR=held):
            response = self.client.get(PAGE)

        self.assertContains(response, reverse("plugin_manifest"))
        self.assertNotContains(response, "Jellyfin plugin is not offered here yet")

    def test_a_server_with_no_plugin_to_offer_says_so_rather_than_a_dead_address(self):
        # The address would answer 404: an administrator would hunt the fault on their own server.
        empty = Path(self.enterContext(tempfile.TemporaryDirectory()))
        services.connect(self.user)

        with override_settings(JELLYFIN_PLUGIN_DIR=empty):
            response = self.client.get(PAGE)

        self.assertNotContains(response, reverse("plugin_manifest"))
        self.assertContains(response, "Jellyfin plugin is not offered here yet")

    def test_a_manifest_that_cannot_be_served_is_not_offered_either(self):
        held = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (held / "manifest.json").write_text("{ half copied", encoding="utf-8")
        services.connect(self.user)

        with (
            override_settings(JELLYFIN_PLUGIN_DIR=held),
            self.assertLogs("moviebuff.plugin_release"),
        ):
            response = self.client.get(PAGE)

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
            response = self.client.get(PAGE)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Jellyfin plugin is not offered here yet")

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
        # The secret is long and independent of the row: four connections share no part of it.
        self.assertGreaterEqual(len(mine.get().secret), 32)
        self.assertEqual(MediaServerConnection.objects.values("secret").distinct().count(), 4)

    def test_saving_switches_off_what_the_form_no_longer_carries(self):
        # An unchecked switch sends nothing: reading the model instead would never turn one off.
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

        response = self.client.post(reverse("connection_delete", args=[connection.pk]))

        self.assertRedirects(response, PANEL)
        self.assertFalse(MediaServerConnection.objects.exists())
        self.assertFalse(InboxEvent.objects.exists())


class FirstGestureTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("member", password="pass-for-tests")

    def setUp(self):
        self.client.force_login(self.user)

    def test_asking_for_a_code_makes_the_connection_and_shows_the_code(self):
        response = self.client.post(
            reverse("connection_start", args=[JELLYFIN]), {"then": "bind"}, follow=True
        )

        connection = MediaServerConnection.objects.get(user=self.user)
        self.assertRedirects(response, PAGE)
        self.assertTrue(connection.is_binding)
        self.assertContains(response, connection.bind_code)
        # The page looks again by itself until the server has spoken.
        self.assertContains(response, 'http-equiv="refresh"')
        heard_from(connection)
        self.assertNotContains(self.client.get(PAGE), 'http-equiv="refresh"')

    def test_an_address_refused_on_the_first_gesture_comes_back_beside_the_field(self):
        response = self.client.post(
            reverse("connection_start", args=[JELLYFIN]),
            {"then": "pair", "base_url": "not an address"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "moviebuff/bring_from.html")
        self.assertContains(response, "invalid-feedback")
        self.assertContains(response, 'value="not an address"')

    def test_a_refused_key_is_drawn_unfolded_beside_its_field(self):
        response = self.client.post(
            reverse("connection_start", args=[JELLYFIN]),
            {"then": "pull", "base_url": "not an address", "token": "a-key"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '<details class="svc-fold" open>')
        self.assertContains(response, "invalid-feedback")

    def test_with_an_import_waiting_a_form_is_refused_where_the_member_can_read_it(self):
        # The page draws the waiting import instead of every way in, so a field complaint would be
        # invisible.
        ImportJob.objects.create(user=self.user, source="letterboxd", state=ImportJob.REVIEW)

        for then in ("pair", "pull"):
            response = self.client.post(
                reverse("connection_start", args=[JELLYFIN]),
                {"then": then, "base_url": "not an address"},
                follow=True,
            )
            self.assertRedirects(response, PAGE)
            self.assertContains(response, "Finish or discard the import")

    def test_a_gesture_nobody_offers_only_makes_the_connection(self):
        response = self.client.post(reverse("connection_start", args=[JELLYFIN]), {"then": "x"})

        self.assertRedirects(response, PAGE)
        self.assertFalse(MediaServerConnection.objects.get(user=self.user).is_binding)


class WayBackTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("member", password="pass-for-tests")

    def setUp(self):
        self.client.force_login(self.user)

    def back_link(self, address):
        page = self.client.get(address).content.decode()
        return re.search(r'href="/settings/\?tab=(\w+)"', page).group(1)

    def test_with_nothing_said_a_media_server_leads_back_to_connections(self):
        self.assertEqual(self.back_link(PAGE), "connections")

    def test_the_tab_a_tile_was_pressed_on_is_kept_for_that_service(self):
        self.assertEqual(self.back_link(f"{PAGE}?from=import"), "import")
        # Every button on the page comes back by redirect, which says nothing.
        self.assertEqual(self.back_link(PAGE), "import")
        self.assertEqual(self.back_link(f"{PAGE}?from=connections"), "connections")
        self.assertEqual(self.back_link(f"{PAGE}?from=elsewhere"), "connections")


class BackfillBudgetTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        # Counted in the cache, which no test rolls back.
        cls.user = get_user_model().objects.create_user("member", password="pass-for-tests")

    def setUp(self):
        self.connection = services.connect(self.user)
        self.client.force_login(self.user)

    def ask(self):
        # Names do not resolve in a test: the form's judged address stands in.
        with patch("connections.forms.safe_base_url", side_effect=lambda url: url):
            return self.client.post(
                reverse("connection_pull", args=[self.connection.pk]),
                {"base_url": "https://jellyfin.example.org", "token": "a-key"},
            )

    def test_a_member_asking_over_and_over_is_held_off(self):
        # Each press sends a worker to a member-chosen address up to fifty times; the running-fetch
        # guard misses a fetch finishing before the next press.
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
        # Rotating somebody else's secret silences their media server without touching their
        # account.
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
        # Arming writes an address and key onto somebody else's row: the import would land on its
        # owner.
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

        response = self.client.get(PAGE)

        self.assertContains(response, "on its way")
        # Offering it again would arm a second key over the first.
        self.assertNotContains(response, "Get my library")

    def test_the_reason_the_last_attempt_stopped_is_on_the_panel_with_the_form(self):
        services.finish_backfill(
            self.connection, error="Your media server refused that access token."
        )

        response = self.client.get(PAGE)

        self.assertContains(response, "refused that access token")
        self.assertContains(response, "Get my library")

    def test_a_connection_nobody_has_asked_anything_of_shows_only_the_form(self):
        response = self.client.get(PAGE)

        self.assertContains(response, "Get my library")
        self.assertNotContains(response, "on its way")

    def test_a_running_fetch_is_not_said_to_have_finished_with_the_key(self):
        # The key is on the row until a worker picks up: do not state as done what has not happened.
        services.arm_backfill(
            self.connection, base_url="https://jellyfin.example.org", token="a-key"
        )

        response = self.client.get(PAGE)

        self.assertNotContains(response, "was wiped")
        self.assertNotContains(response, "a-key")

    def test_a_fetch_nothing_ever_came_back_from_says_so_and_offers_the_form(self):
        # A killed worker clears nothing: without an expiring stamp the member reads "on its way"
        # for good.
        services.arm_backfill(
            self.connection, base_url="https://jellyfin.example.org", token="a-key"
        )
        MediaServerConnection.objects.filter(pk=self.connection.pk).update(
            pull_started_at=timezone.now() - PULL_DEADLINE - timedelta(minutes=1)
        )

        response = self.client.get(PAGE)

        self.assertContains(response, "never finished")
        self.assertContains(response, "Get my library")
        self.assertNotContains(response, "on its way")


# A kind that answers for one switch and cannot be dialled: the panel must read both off the
# register.
A_SECOND_KIND = Service(
    key="tapedeck",
    name="Tapedeck",
    switches=(Switch("record_plays", "What I watch to the end"),),
)


class SeveralKindsTests(TestCase):
    """The panel with more than one kind of server in the register.

    A kind added to the register must be drawn and saved by a page never told of it.
    """

    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("member", password="pass-for-tests")

    def setUp(self):
        self.client.force_login(self.user)

    def test_every_kind_is_offered_and_each_leads_to_its_own_page(self):
        services.connect(self.user, service=JELLYFIN)

        with patch.dict(KNOWN, {A_SECOND_KIND.key: A_SECOND_KIND}):
            response = self.client.get(PANEL)
            theirs = self.client.get(reverse("bring_from", args=[A_SECOND_KIND.key]))

        self.assertContains(response, "Tapedeck")
        self.assertContains(response, reverse("bring_from", args=[A_SECOND_KIND.key]))
        self.assertContains(response, PAGE)
        self.assertEqual(theirs.status_code, 200)
        self.assertContains(theirs, "Tapedeck")

    def test_two_connected_servers_each_keep_their_address_on_their_own_page(self):
        first = heard_from(services.connect(self.user, service=JELLYFIN))
        second = heard_from(services.connect(self.user, service=A_SECOND_KIND.key))

        with patch.dict(KNOWN, {A_SECOND_KIND.key: A_SECOND_KIND}):
            tab = self.client.get(PANEL)
            mine = self.client.get(PAGE)
            theirs = self.client.get(reverse("bring_from", args=[A_SECOND_KIND.key]))

        self.assertContains(tab, "Jellyfin")
        self.assertContains(tab, "Tapedeck")
        self.assertContains(mine, reverse("connection_hook", args=[first.secret]))
        self.assertNotContains(mine, reverse("connection_hook", args=[second.secret]))
        self.assertContains(theirs, reverse("connection_hook", args=[second.secret]))

    def test_the_forms_on_one_page_share_no_field_id(self):
        # Ids are one namespace: a shared id makes a label focus the other road's field.
        heard_from(services.connect(self.user, service=JELLYFIN))

        page = self.client.get(PAGE).content.decode()

        drawn = re.findall(r'id="(id_[^"]*)"', page)
        self.assertGreater(len(drawn), 8)
        self.assertEqual(len(drawn), len(set(drawn)))
        self.assertIn("id_jellyfin_base_url", drawn)
        self.assertIn("id_pair_jellyfin_base_url", drawn)

    def test_a_kind_is_drawn_and_saved_only_the_switches_it_answers_for(self):
        connection = heard_from(services.connect(self.user, service=A_SECOND_KIND.key))
        # Off to begin with, so that a POST turning it on has something to prove.
        MediaServerConnection.objects.filter(pk=connection.pk).update(record_ratings=False)

        with patch.dict(KNOWN, {A_SECOND_KIND.key: A_SECOND_KIND}):
            response = self.client.get(reverse("bring_from", args=[A_SECOND_KIND.key]))
            self.client.post(
                reverse("connection_save", args=[connection.pk]),
                {"record_plays": "on", "record_ratings": "on"},
            )

        self.assertContains(response, 'name="record_plays"')
        # A switch this kind cannot answer for is not drawn, and a POST naming it sets nothing.
        self.assertNotContains(response, 'name="record_ratings"')
        connection.refresh_from_db()
        self.assertTrue(connection.record_plays)
        self.assertFalse(connection.record_ratings)

    def test_a_kind_this_server_cannot_dial_is_offered_no_fetch_at_all(self):
        connection = services.connect(self.user, service=A_SECOND_KIND.key)

        with patch.dict(KNOWN, {A_SECOND_KIND.key: A_SECOND_KIND}):
            response = self.client.get(reverse("bring_from", args=[A_SECOND_KIND.key]))
            refused = self.client.post(
                reverse("connection_pull", args=[connection.pk]),
                {"base_url": "https://tapedeck.example.org", "token": "a-key"},
            )

        self.assertNotContains(response, "Get my library")
        # A POST made by hand arms nothing: no member-chosen address is written for a worker to
        # dial.
        self.assertEqual(refused.status_code, 404)
        connection.refresh_from_db()
        self.assertEqual(connection.pull_token, "")
        self.assertFalse(connection.is_pulling)

    def test_a_kind_this_server_never_heard_of_is_not_a_connection(self):
        # Taken on trust, the kind in the address would put any string in the column.
        response = self.client.post(reverse("connection_start", args=["not-a-server"]))

        self.assertEqual(response.status_code, 404)
        self.assertFalse(MediaServerConnection.objects.exists())

    def test_a_connection_whose_kind_was_dropped_still_draws_with_a_way_out(self):
        # A kind removed from the register is still the member's: the page must not raise.
        connection = services.connect(self.user, service="gone-from-here")

        tab = self.client.get(PANEL)
        response = self.client.get(reverse("bring_from", args=["gone-from-here"]))

        self.assertContains(tab, reverse("bring_from", args=["gone-from-here"]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, reverse("connection_delete", args=[connection.pk]))
        self.assertContains(response, reverse("connection_regenerate", args=[connection.pk]))
        # Leaving it does not redirect to a page that is gone.
        gone = self.client.post(reverse("connection_delete", args=[connection.pk]), follow=True)
        self.assertEqual(gone.status_code, 200)
