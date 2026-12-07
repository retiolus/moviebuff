"""A member's Plex: its webhooks arriving, what they write, and the sign-in that wires them.

Plex is faked at :class:`connectors.plex_connector.PlexAccount`.
"""

import json
from unittest.mock import patch
from urllib.parse import quote

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.http import UnreadablePostError
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from requests import HTTPError, Response

from connections import ingest, plex, tasks
from connections.known_services import JELLYFIN, PLEX
from connections.models import InboxEvent, MediaServerConnection
from connections.tests.test_ingest import no_tmdb
from connections.tests.test_plex_webhook import HOLDER, a_film, a_webhook, an_episode
from connectors.media_server import Refusal, ServerRefused
from connectors.plex_connector import PlexAccount, SignInLapsed
from connectors.tmdb_connector import TMDbConnector
from imports.models import ImportJob
from imports.plex import client_id_for
from moviebuff.viewings import SOURCE_PLEX
from movies.models import Movie, Watched
from tv.models import TvEpisode, TvSeason, TvShow, TvWatch
from users.models import UserProfile

DOMAIN = "moviebuff.example"
SOMEBODY_ELSES_HOOK = "https://example.org/plex-hook"
PLEX_PAGE = reverse("bring_from", args=[PLEX])


def a_plex_connection(user, **fields):
    return MediaServerConnection.objects.create(user=user, service=PLEX, **fields)


@override_settings(DOMAIN_NAME=DOMAIN)
class HookTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("member", password="pass-for-tests")

    def setUp(self):
        self.connection = a_plex_connection(
            self.user, remote_user_id=HOLDER, remote_user_name="reader"
        )

    def post(self, webhook, *, thumb=True):
        """Post a webhook the way Plex Media Server does: a form, often with a poster."""
        form = {"payload": json.dumps(webhook)}
        if thumb:
            form["thumb"] = SimpleUploadedFile("thumb.jpg", b"\xff\xd8" + b"x" * 6000, "image/jpeg")
        with patch.object(tasks.process_event, "apply_async") as handed_over:
            response = self.client.post(
                reverse("connection_hook", args=[self.connection.secret]), data=form
            )
        return response, handed_over

    def test_the_holder_finishing_a_film_is_kept_in_moviebuffs_own_words(self):
        response, handed_over = self.post(a_webhook())

        self.assertEqual(response.status_code, 202)
        event = InboxEvent.objects.get()
        body = json.loads(event.body)
        self.assertEqual(body["event"], "watched")
        self.assertEqual(body["user_id"], HOLDER)
        self.assertEqual(body["item"]["provider_ids"]["tmdb"], "65")
        # The poster beside it is not kept anywhere.
        self.assertNotIn("thumb", event.body)
        handed_over.assert_called_once_with((event.pk,), countdown=tasks.BURST_WAIT)

    def test_what_is_not_the_holders_finished_play_or_rating_is_answered_and_forgotten(self):
        for webhook in (a_webhook("media.play"), a_webhook(user=False), a_webhook("library.new")):
            with self.subTest(event=webhook["event"], user=webhook["user"]):
                response, handed_over = self.post(webhook)

                self.assertEqual(response.status_code, 204)
                self.assertFalse(InboxEvent.objects.exists())
                handed_over.assert_not_called()

    def test_what_is_forgotten_spends_nothing_of_what_is_kept(self):
        # Plex sends every play, pause and library addition, and never sends a refused one again.
        with patch("connections.views.HOOK_RATELIMIT", 2):
            for _ in range(3):
                self.post(a_webhook("media.pause"))
            response, _ = self.post(a_webhook())

        self.assertEqual(response.status_code, 202)

    def test_a_connection_linked_by_hand_takes_the_account_plex_names(self):
        self.connection.remote_user_id = ""
        self.connection.remote_user_name = ""
        self.connection.save()

        self.post(a_webhook())

        self.assertEqual(json.loads(InboxEvent.objects.get().body)["user_id"], "Reader")

    def test_a_form_without_a_webhook_in_it_is_refused(self):
        response = self.client.post(
            reverse("connection_hook", args=[self.connection.secret]), data={"other": "x"}
        )

        self.assertEqual(response.status_code, 400)
        self.assertFalse(InboxEvent.objects.exists())

    def test_a_body_past_the_plex_cap_is_refused_before_it_is_read(self):
        response = self.client.post(
            reverse("connection_hook", args=[self.connection.secret]),
            data=b"x",
            content_type="application/octet-stream",
            CONTENT_LENGTH=str(4 * 1024 * 1024 + 1),
        )

        self.assertEqual(response.status_code, 413)

    def test_a_body_that_does_not_say_its_length_is_refused(self):
        response = self.client.post(
            reverse("connection_hook", args=[self.connection.secret]),
            data={"payload": json.dumps(a_webhook())},
            CONTENT_LENGTH="",
        )

        self.assertEqual(response.status_code, 411)
        self.assertFalse(InboxEvent.objects.exists())

    def test_a_webhook_cut_off_on_the_way_is_refused_rather_than_an_error(self):
        with patch(
            "django.http.request.HttpRequest._load_post_and_files",
            side_effect=UnreadablePostError("cut"),
        ):
            response, _ = self.post(a_webhook())

        self.assertEqual(response.status_code, 400)

    def test_a_poster_too_big_for_jellyfin_is_let_through_for_plex(self):
        form = {
            "payload": json.dumps(a_webhook()),
            "thumb": SimpleUploadedFile("t.jpg", b"x" * (ingest.MAX_BODY_BYTES * 2), "image/jpeg"),
        }
        with patch.object(tasks.process_event, "apply_async"):
            response = self.client.post(
                reverse("connection_hook", args=[self.connection.secret]), data=form
            )

        self.assertEqual(response.status_code, 202)


class WhatItWritesTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("member", password="pass-for-tests")
        self.connection = a_plex_connection(
            self.user, remote_user_id=HOLDER, remote_user_name="reader"
        )
        no_tmdb(self)

    def arrive(self, webhook):
        """Keep a webhook the way the hook does, then read it the way the worker does."""
        body = json.dumps(plex_document(webhook))
        return ingest.process(InboxEvent.objects.create(connection=self.connection, body=body))

    def test_a_film_finished_on_plex_is_logged_as_seen_on_plex(self):
        movie = Movie.objects.create(tmdb_id=65, title="8 Mile", last_updated=1)

        event = self.arrive(a_webhook())

        self.assertEqual(event.status, InboxEvent.PROCESSED)
        viewing = Watched.objects.get(user=self.user, movie=movie)
        self.assertEqual(viewing.source, SOURCE_PLEX)

    def an_episode_here(self):
        show = TvShow.objects.create(tmdb_id=1399, title="Game of Thrones")
        season = TvSeason.objects.create(
            show=show, season_number=1, episode_count=1, translations={}, credits_read=True
        )
        return TvEpisode.objects.create(season=season, episode_number=1)

    def test_an_episode_is_placed_through_the_series_tmdb_finds_for_it(self):
        episode = self.an_episode_here()

        # Placed where TMDB files it, whatever order the library numbers it in.
        with patch.object(TMDbConnector, "find_episode", return_value=(1399, 1, 1)) as asked:
            event = self.arrive(a_webhook(metadata=an_episode(parentIndex=2, index=3)))

        asked.assert_called_once_with("3254641", "tvdb_id")
        self.assertEqual(event.status, InboxEvent.PROCESSED)
        self.assertTrue(TvWatch.objects.filter(user=self.user, episode=episode).exists())
        self.assertEqual(TvWatch.objects.get(user=self.user, episode=episode).source, SOURCE_PLEX)
        # Kept on the event, so reading it again asks TMDB nothing.
        self.assertEqual(json.loads(event.body)["item"]["series"]["provider_ids"]["tmdb"], "1399")

    def test_an_older_agents_title_new_here_is_found_on_tmdb_by_its_other_numbers(self):
        movie = Movie.objects.create(tmdb_id=65, title="8 Mile", last_updated=1)
        episode = self.an_episode_here()
        cases = (
            (a_film(guid="com.plexapp.agents.imdb://tt0298203?lang=en", Guid=None), 65),
            (
                an_episode(
                    guid="com.plexapp.agents.thetvdb://121361/1/1?lang=en",
                    grandparentGuid="com.plexapp.agents.thetvdb://121361?lang=en",
                    Guid=None,
                    parentIndex=1,
                    index=1,
                ),
                1399,
            ),
        )
        for metadata, found in cases:
            with (
                self.subTest(guid=metadata["guid"]),
                patch.object(TMDbConnector, "find_tmdb_id", return_value=found),
            ):
                event = self.arrive(a_webhook(metadata=metadata))

                self.assertEqual(event.status, InboxEvent.PROCESSED)
        self.assertTrue(Watched.objects.filter(user=self.user, movie=movie).exists())
        self.assertTrue(TvWatch.objects.filter(user=self.user, episode=episode).exists())

    def test_an_episode_without_numbers_of_its_own_waits_to_be_sorted(self):
        # What Plex sends while a library is still being matched.
        self.an_episode_here()

        with (
            patch.object(TMDbConnector, "find_episode") as asked,
            patch("connections.ingest.prepare"),
        ):
            event = self.arrive(a_webhook(metadata=an_episode(Guid=[])))

        asked.assert_not_called()
        self.assertEqual(event.status, InboxEvent.UNRESOLVED)
        self.assertFalse(TvWatch.objects.exists())

    def test_an_episode_known_only_by_tmdbs_own_number_is_found_by_its_series_name(self):
        # What Plex sends for some French series: the episode's TMDB number alone, which TMDB
        # cannot be asked about.
        episode = self.an_episode_here()
        missing = Response()
        missing.status_code = 404
        places = {7: HTTPError(response=missing), 8: {"id": 1}, 1399: {"id": 63056}}

        def read(tv_id, season, number):
            self.assertEqual((season, number), (1, 1))
            if isinstance(places[tv_id], Exception):
                raise places[tv_id]
            return places[tv_id]

        with (
            patch.object(TMDbConnector, "find_episode") as found,
            patch.object(
                TMDbConnector, "search_tv", return_value=[{"id": 7}, {"id": 8}, {"id": 1399}]
            ) as searched,
            patch.object(TMDbConnector, "get_tv_episode_details", side_effect=read),
        ):
            event = self.arrive(a_webhook(metadata=an_episode(Guid=[{"id": "tmdb://63056"}])))

        found.assert_not_called()
        searched.assert_called_once_with("Game of Thrones")
        self.assertEqual(event.status, InboxEvent.PROCESSED)
        self.assertTrue(TvWatch.objects.filter(user=self.user, episode=episode).exists())

    def test_a_series_of_the_same_name_holding_another_episode_is_not_taken(self):
        self.an_episode_here()

        with (
            patch.object(TMDbConnector, "search_tv", return_value=[{"id": 1399}]),
            patch.object(TMDbConnector, "get_tv_episode_details", return_value={"id": 1}),
            patch("connections.ingest.prepare"),
        ):
            event = self.arrive(a_webhook(metadata=an_episode(Guid=[{"id": "tmdb://63056"}])))

        self.assertEqual(event.status, InboxEvent.UNRESOLVED)
        self.assertFalse(TvWatch.objects.exists())

    def test_a_title_named_by_its_own_numbers_asks_nobody(self):
        Movie.objects.create(tmdb_id=65, title="8 Mile", last_updated=1)

        with patch.object(TMDbConnector, "find_episode") as asked:
            self.arrive(a_webhook())

        asked.assert_not_called()

    def test_a_rating_fills_in_a_grade_not_yet_given(self):
        movie = Movie.objects.create(tmdb_id=65, title="8 Mile", last_updated=1)
        self.arrive(a_webhook())
        viewing = Watched.objects.filter(user=self.user, movie=movie)

        # Plex's ten and one are five stars and half a star, never a Jellyfin like.
        for given, kept in ((8.0, 4.0), (10.0, 5.0), (1.0, 0.5)):
            with self.subTest(given):
                viewing.update(rating=None)

                self.arrive(a_webhook("media.rate", rating=given))

                self.assertEqual(viewing.get().rating, kept)

    def test_switches_off_are_honoured(self):
        Movie.objects.create(tmdb_id=65, title="8 Mile", last_updated=1)
        self.connection.record_plays = False
        self.connection.save()

        event = self.arrive(a_webhook())

        self.assertEqual(event.status, InboxEvent.IGNORED)
        self.assertFalse(Watched.objects.exists())


def plex_document(webhook):
    from connectors.plex_webhook import document

    return document(webhook, holder_id=HOLDER, holder_name="reader")


@override_settings(DOMAIN_NAME=DOMAIN)
class LinkTests(TestCase):
    """The sign-in that puts this connection's address on the account, or takes it off."""

    def setUp(self):
        self.user = get_user_model().objects.create_user("member", password="pass-for-tests")
        self.connection = a_plex_connection(self.user)
        self.ours = plex.hook_url(self.connection)
        self.opened = self.open()
        self.set_hooks = []
        self.signed_out = 0

    def open(self, *, leaving=False, pin="4242"):
        with patch.object(PlexAccount, "open_pin", return_value=(pin, "code")):
            plex.open_sign_in(self.connection, back="https://x/back/", leaving=leaving)
        self.connection.refresh_from_db()
        return self.connection.pull_code_at.isoformat()

    def run_link_with_pin_patched(self, *, patient=True):
        """Run the task with the PIN's answers left to the caller's own patch."""
        with (
            patch.object(
                PlexAccount,
                "holder",
                return_value={"id": HOLDER, "name": "reader", "webhooks": True},
            ),
            patch.object(PlexAccount, "webhooks", return_value=[]),
            patch.object(PlexAccount, "set_webhooks", side_effect=self.set_hooks.append),
            patch.object(PlexAccount, "sign_out"),
        ):
            tasks.link_plex.apply(args=(self.connection.pk, self.opened, patient))

    def run_link(self, *, token="the-token", hooks=(), webhooks=True, patient=True):
        def sign_out(account):
            self.signed_out += 1

        with (
            patch.object(PlexAccount, "pin_token", return_value=token),
            patch.object(
                PlexAccount,
                "holder",
                return_value={"id": HOLDER, "name": "reader", "webhooks": webhooks},
            ),
            patch.object(PlexAccount, "webhooks", return_value=list(hooks)),
            patch.object(PlexAccount, "set_webhooks", side_effect=self.set_hooks.append),
            patch.object(PlexAccount, "sign_out", sign_out),
        ):
            tasks.link_plex.apply(args=(self.connection.pk, self.opened, patient))

    def test_linking_puts_this_address_beside_the_others_and_ends_the_token(self):
        stale = f"https://{DOMAIN}/connections/hook/an-older-secret/"

        self.run_link(hooks=[SOMEBODY_ELSES_HOOK, stale])

        self.assertEqual(self.set_hooks, [[SOMEBODY_ELSES_HOOK, self.ours]])
        self.assertEqual(self.signed_out, 1)
        self.connection.refresh_from_db()
        self.assertEqual(
            (self.connection.remote_user_id, self.connection.remote_user_name), (HOLDER, "reader")
        )
        self.assertEqual((self.connection.pull_secret, self.connection.pull_error), ("", ""))
        self.assertIsNone(self.connection.pull_code_at)

    def test_an_account_without_plex_pass_is_told_so_and_nothing_is_written(self):
        self.run_link(webhooks=False)

        self.assertEqual(self.set_hooks, [])
        self.assertEqual(self.signed_out, 1)
        self.connection.refresh_from_db()
        self.assertIn("Plex Pass", self.connection.pull_error)
        self.assertEqual(self.connection.remote_user_id, "")

    def test_leaving_takes_this_servers_addresses_off_and_the_connection_with_them(self):
        self.opened = self.open(leaving=True)

        self.run_link(hooks=[SOMEBODY_ELSES_HOOK, self.ours])

        self.assertEqual(self.set_hooks, [[SOMEBODY_ELSES_HOOK]])
        self.assertEqual(self.signed_out, 1)
        self.assertFalse(MediaServerConnection.objects.filter(pk=self.connection.pk).exists())

    def test_a_sign_in_not_yet_approved_is_said_and_left_for_the_last_look(self):
        self.run_link(token="")

        self.connection.refresh_from_db()
        # Plex keeps the PIN open for half an hour: an approval made after the
        # member came back is still read by the run booked for its end.
        self.assertEqual(self.connection.pull_secret, "4242")
        self.assertIsNone(self.connection.pull_started_at)
        self.assertIn("approved", self.connection.pull_error)
        self.assertEqual(self.signed_out, 0)

    def test_a_pin_lapsed_by_the_last_look_is_forgotten_silently(self):
        with patch.object(PlexAccount, "pin_token", side_effect=SignInLapsed(Refusal.SIGN_IN_OVER)):
            tasks.link_plex.apply(args=(self.connection.pk, self.opened, False))

        self.connection.refresh_from_db()
        self.assertEqual((self.connection.pull_secret, self.connection.pull_error), ("", ""))

    def test_finishing_leaves_a_sign_in_opened_since_alone(self):
        earlier = MediaServerConnection.objects.get(pk=self.connection.pk)
        MediaServerConnection.objects.filter(pk=earlier.pk).update(
            pull_secret="5555", pull_code_at=timezone.now()
        )

        plex.finish(earlier, error="stopped")

        self.connection.refresh_from_db()
        self.assertEqual((self.connection.pull_secret, self.connection.pull_error), ("5555", ""))

    def test_the_last_look_reads_the_pin_until_plex_says_it_is_gone(self):
        # An approval in the PIN's last minutes, from a member who never came back,
        # is still read: the look keeps asking until Plex itself says the PIN lapsed.
        with patch.object(PlexAccount, "pin_token", side_effect=["", "", "the-token"]):
            self.run_link_with_pin_patched(patient=False)

        self.assertEqual(self.set_hooks, [[self.ours]])

    def test_the_last_look_stops_without_a_word_when_plex_lets_the_pin_go(self):
        lapsed = SignInLapsed(Refusal.SIGN_IN_OVER)
        with patch.object(PlexAccount, "pin_token", side_effect=["", "", lapsed]):
            self.run_link_with_pin_patched(patient=False)

        self.connection.refresh_from_db()
        self.assertEqual((self.connection.pull_secret, self.connection.pull_error), ("", ""))
        self.assertIsNone(self.connection.pull_started_at)
        self.assertEqual(self.set_hooks, [])

    def test_the_last_look_waits_for_a_run_already_under_way(self):
        # Two runs reading one PIN: removing the device after either would end
        # the token the other is writing with.
        MediaServerConnection.objects.filter(pk=self.connection.pk).update(
            pull_started_at=timezone.now()
        )

        with patch.object(PlexAccount, "pin_token") as read:
            tasks.link_plex.apply(args=(self.connection.pk, self.opened, False))

        read.assert_not_called()

    def test_the_connection_and_the_import_are_two_devices_on_the_account(self):
        # Ending one's token removes its device, which must not end the other's.
        self.assertNotEqual(plex._account(self.user).client_id, client_id_for(self.user))

    def test_the_run_at_the_pins_end_forgets_one_never_approved_silently(self):
        self.run_link(token="", patient=False)

        self.connection.refresh_from_db()
        self.assertEqual((self.connection.pull_secret, self.connection.pull_error), ("", ""))

    def test_the_run_at_the_pins_end_links_a_member_who_approved_and_never_came_back(self):
        self.run_link(patient=False)

        self.assertEqual(self.set_hooks, [[self.ours]])

    def test_a_run_for_a_sign_in_since_replaced_does_nothing(self):
        stale = self.opened
        # Past the last look, a press opens another PIN.
        self.connection.pull_code_at -= plex.LAST_LOOK
        self.connection.save()
        self.opened = self.open(pin="5555")

        with patch.object(PlexAccount, "pin_token") as read:
            tasks.link_plex.apply(args=(self.connection.pk, stale))

        read.assert_not_called()

    def test_a_pin_already_spent_by_another_run_is_not_used_twice(self):
        with patch.object(plex, "spend", side_effect=plex.NothingToSpend):
            self.run_link()

        self.assertEqual(self.set_hooks, [])
        # What this run was handed is ended all the same.
        self.assertEqual(self.signed_out, 1)

    def test_a_member_held_back_is_not_linked_and_the_token_is_ended(self):
        with patch("connections.tasks.is_held_back", return_value=True):
            self.run_link()

        self.assertEqual(self.set_hooks, [])
        self.assertEqual(self.signed_out, 1)
        self.connection.refresh_from_db()
        self.assertIn("held back", self.connection.pull_error)

    def test_plex_refusing_the_list_is_said_and_the_token_still_ended(self):
        refused = ServerRefused(500, Refusal.PLEX_REFUSED)
        with patch.object(PlexAccount, "set_webhooks", side_effect=refused):
            with (
                patch.object(PlexAccount, "pin_token", return_value="t"),
                patch.object(
                    PlexAccount, "holder", return_value={"id": "1", "name": "r", "webhooks": True}
                ),
                patch.object(PlexAccount, "webhooks", return_value=[]),
                patch.object(PlexAccount, "sign_out") as signed_out,
            ):
                tasks.link_plex.apply(args=(self.connection.pk, self.opened))

        signed_out.assert_called_once()
        self.connection.refresh_from_db()
        self.assertIn("Plex refused the request with error 500", self.connection.pull_error)

    def test_the_reason_is_written_in_the_members_language(self):
        UserProfile.objects.filter(user=self.user).update(language="fr")

        self.run_link(webhooks=False)

        self.connection.refresh_from_db()
        self.assertIn("Plex Pass", self.connection.pull_error)
        self.assertNotIn("only with", self.connection.pull_error)

    def test_only_this_servers_own_hooks_count_as_ours(self):
        for url, ours in (
            (f"https://{DOMAIN}/connections/hook/abc/", True),
            (f"https://{DOMAIN}/connections/other/", False),
            ("https://evil.example/connections/hook/abc/", False),
            (f"https://{DOMAIN}.evil.example/connections/hook/abc/", False),
        ):
            with self.subTest(url=url):
                self.assertEqual(plex.is_ours(url), ours)


@override_settings(DOMAIN_NAME=DOMAIN)
class PagesTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("member", password="pass-for-tests")

    def setUp(self):
        self.client.force_login(self.user)
        self.connection = a_plex_connection(self.user)

    def test_signing_in_sends_the_member_to_plex_and_books_the_last_look(self):
        with (
            patch.object(PlexAccount, "open_pin", return_value=("4242", "the-code")),
            patch.object(tasks.link_plex, "apply_async") as booked,
        ):
            response = self.client.post(reverse("plex_sign_in", args=[self.connection.pk]))

        self.assertContains(response, "https://app.plex.tv/auth#?")
        self.assertContains(response, "the-code")
        booked.assert_called_once()
        # Before the PIN lapses at thirty minutes, or Plex no longer answers for it.
        self.assertLess(booked.call_args.kwargs["countdown"], 30 * 60 - 60)
        self.connection.refresh_from_db()
        self.assertEqual(self.connection.pull_secret, "4242")
        self.assertFalse(self.connection.leaving)

    def sign_in(self):
        with (
            patch.object(PlexAccount, "open_pin", return_value=("4242", "the-code")) as opened,
            patch.object(tasks.link_plex, "apply_async"),
        ):
            response = self.client.post(reverse("plex_sign_in", args=[self.connection.pk]))
        return response, opened

    def test_coming_back_sends_a_worker_once(self):
        response, _ = self.sign_in()
        back = plex.back_path(MediaServerConnection.objects.get(pk=self.connection.pk))
        self.assertContains(response, quote(back, safe=""))

        with patch.object(tasks.link_plex, "delay") as sent:
            self.client.get(back)
            self.client.get(back)

        sent.assert_called_once()
        self.connection.refresh_from_db()
        self.assertTrue(self.connection.is_pulling)

    def test_coming_back_from_anywhere_but_plex_does_nothing(self):
        self.sign_in()

        with patch.object(tasks.link_plex, "delay") as sent:
            self.client.get(reverse("plex_back", args=[self.connection.pk]))
            self.client.get(reverse("plex_back", args=[self.connection.pk]) + "?n=guessed")

        sent.assert_not_called()

    def test_the_pin_plex_opens_is_sent_whole(self):
        strong = "il4rg44irjofombbp57jkwfo6"
        with (
            patch.object(PlexAccount, "open_pin", return_value=("4242", strong)),
            patch.object(tasks.link_plex, "apply_async"),
        ):
            response = self.client.post(reverse("plex_sign_in", args=[self.connection.pk]))

        self.assertContains(response, f"code={strong}")

    def test_a_pin_too_close_to_its_end_is_not_reused_and_is_ended_first(self):
        self.sign_in()
        MediaServerConnection.objects.filter(pk=self.connection.pk).update(
            pull_code_at=timezone.now() - plex.REUSE
        )

        # Approved and never come back from: its last look will not come for the new PIN.
        with (
            patch.object(PlexAccount, "pin_token", return_value="left-behind"),
            patch.object(PlexAccount, "sign_out") as ended,
        ):
            _, opened = self.sign_in()

        opened.assert_called_once()
        ended.assert_called_once()

    def test_disconnecting_here_only_during_a_sign_in_ends_its_pin(self):
        self.sign_in()

        with (
            patch.object(PlexAccount, "pin_token", return_value="left-behind"),
            patch.object(PlexAccount, "sign_out") as ended,
        ):
            self.client.post(reverse("connection_delete", args=[self.connection.pk]))

        ended.assert_called_once()
        self.assertFalse(MediaServerConnection.objects.filter(pk=self.connection.pk).exists())

    def test_coming_back_when_no_worker_can_be_sent_keeps_the_pin_for_the_last_look(self):
        self.sign_in()
        back = plex.back_path(MediaServerConnection.objects.get(pk=self.connection.pk))

        with patch.object(tasks.link_plex, "delay", side_effect=OSError("no broker")):
            self.client.get(back)

        self.connection.refresh_from_db()
        self.assertEqual(self.connection.pull_secret, "4242")
        self.assertIsNone(self.connection.pull_started_at)

    def test_signing_in_again_sends_the_member_back_to_the_pin_still_open(self):
        self.sign_in()
        response, opened = self.sign_in()

        # A second PIN would leave the first one's token, if approved, for nobody to end.
        opened.assert_not_called()
        self.assertContains(response, "the-code")
        self.connection.refresh_from_db()
        self.assertEqual(self.connection.pull_secret, "4242")

    def test_a_sign_in_whose_last_look_cannot_be_booked_is_not_sent_to_plex(self):
        with (
            patch.object(PlexAccount, "open_pin", return_value=("4242", "the-code")),
            patch.object(tasks.link_plex, "apply_async", side_effect=OSError("no broker")),
        ):
            response = self.client.post(
                reverse("plex_sign_in", args=[self.connection.pk]), follow=True
            )

        self.assertNotContains(response, "app.plex.tv")
        self.connection.refresh_from_db()
        self.assertEqual(self.connection.pull_secret, "")

    def test_the_roads_of_a_jellyfin_server_are_closed_to_a_plex_connection(self):
        for name in (
            "connection_bind",
            "connection_drop_code",
            "connection_pair",
            "connection_claim",
            "connection_unpair",
            "connection_pull",
            "connection_browse",
        ):
            with self.subTest(name=name):
                response = self.client.post(reverse(name, args=[self.connection.pk]))
                self.assertEqual(response.status_code, 404)

    def test_another_members_or_another_kinds_connection_is_not_found(self):
        jellyfin = MediaServerConnection.objects.create(user=self.user, service=JELLYFIN)
        theirs = a_plex_connection(get_user_model().objects.create_user("other", password="x-y"))

        for pk in (jellyfin.pk, theirs.pk):
            with self.subTest(pk=pk):
                self.assertEqual(
                    self.client.post(reverse("plex_sign_in", args=[pk])).status_code, 404
                )
                self.assertEqual(self.client.get(reverse("plex_back", args=[pk])).status_code, 404)

    def test_the_page_offers_the_sign_in_then_says_whom_it_is_linked_with(self):
        response = self.client.get(PLEX_PAGE)
        self.assertContains(response, reverse("plex_sign_in", args=[self.connection.pk]))
        self.assertContains(response, "Plex Pass and a Plex server")
        self.assertNotContains(response, "Disconnect here only")

        self.connection.remote_user_id = HOLDER
        self.connection.remote_user_name = "reader"
        self.connection.save()
        response = self.client.get(PLEX_PAGE)
        self.assertContains(response, "reader")
        self.assertContains(response, "Sign in to Plex again")
        self.assertContains(response, "Disconnect here only")
        self.assertNotContains(response, "Give me a code")
        self.assertNotContains(response, reverse("connection_browse", args=[self.connection.pk]))

    def test_the_first_press_makes_the_connection_and_sends_the_member_to_plex(self):
        self.connection.delete()
        with (
            patch.object(PlexAccount, "open_pin", return_value=("4242", "the-code")),
            patch.object(tasks.link_plex, "apply_async"),
        ):
            response = self.client.post(reverse("connection_start", args=[PLEX]), {"then": "plex"})

        self.assertContains(response, "https://app.plex.tv/auth#?")
        made = MediaServerConnection.objects.get(user=self.user, service=PLEX)
        self.assertEqual(made.pull_secret, "4242")

    def test_a_jellyfin_gesture_is_never_taken_on_a_plex_connection(self):
        response = self.client.post(reverse("connection_start", args=[PLEX]), {"then": "bind"})

        self.assertRedirects(response, PLEX_PAGE, fetch_redirect_response=False)
        self.connection.refresh_from_db()
        self.assertFalse(self.connection.is_binding)

    def test_once_imported_a_linked_plex_offers_to_read_it_again(self):
        # A title marked watched by hand reaches nobody's hook: the import reads it,
        # signed in as the import, and skips what the hook already logged that day.
        self.connection.remote_user_id = HOLDER
        self.connection.remote_user_name = "reader"
        self.connection.save()
        ImportJob.objects.create(user=self.user, source="plex", state=ImportJob.DONE)

        response = self.client.get(PLEX_PAGE)

        self.assertContains(response, "Import again</summary>")
        self.assertContains(response, f'action="{reverse("import_plex_sign_in")}"')
        self.assertContains(response, f'data-plex-client="{client_id_for(self.user)}"')
        # Without Remote Access only the plex.tv account is read, which a server's
        # own marks do not reach: the member is told before signing in.
        self.assertContains(response, "Reads your server only if Remote Access is on")

    def test_a_link_under_way_is_said_without_a_button(self):
        self.connection.pull_started_at = timezone.now()
        self.connection.save()

        response = self.client.get(PLEX_PAGE)

        self.assertContains(response, "Plex is being linked.")
        self.assertNotContains(response, "Sign in to Plex</button>")


class AccountCallsTests(TestCase):
    """The three calls linking takes, shaped as plex.tv answered them on 2026-11-11."""

    def call(self, method_name, answer, *args):
        account = PlexAccount("client", "token")
        with (
            patch(
                "connectors.plex_connector.checked_base_url", return_value=("https://plex.tv", [])
            ),
            patch("connectors.plex_connector.fetch_json", return_value=answer) as fetched,
        ):
            result = getattr(account, method_name)(*args)
        return result, fetched

    def test_the_holder_is_its_number_its_name_and_whether_it_may_have_webhooks(self):
        answer = {
            "id": 890187893,
            "username": "reader",
            "subscription": {"active": True, "features": ["sync", "webhooks"]},
        }

        holder, _ = self.call("holder", answer)

        self.assertEqual(holder, {"id": "890187893", "name": "reader", "webhooks": True})
        answer["subscription"] = {"active": False, "features": ["sync"]}
        self.assertFalse(self.call("holder", answer)[0]["webhooks"])

    def test_the_webhooks_are_read_as_their_addresses(self):
        hooks, fetched = self.call("webhooks", [{"url": SOMEBODY_ELSES_HOOK}, {"url": 3}, "x"])

        self.assertEqual(hooks, [SOMEBODY_ELSES_HOOK])
        self.assertTrue(fetched.call_args.args[1].endswith("/api/v2/user/webhooks"))

    def test_the_list_is_written_whole_in_the_query_and_an_empty_one_said_empty(self):
        _, fetched = self.call("set_webhooks", [], ["https://a/1", "https://b/2"])
        method, url = fetched.call_args.args
        self.assertEqual(method, "POST")
        self.assertTrue(
            url.endswith("webhooks?urls%5B%5D=https%3A%2F%2Fa%2F1&urls%5B%5D=https%3A%2F%2Fb%2F2")
        )

        _, fetched = self.call("set_webhooks", [], [])
        self.assertTrue(fetched.call_args.args[1].endswith("webhooks?urls="))


@override_settings(DOMAIN_NAME=DOMAIN)
class PinOpenedInTheBrowserTests(TestCase):
    """A PIN the member's browser opened at plex.tv, so Plex does not warn them."""

    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("member", password="pass-for-tests")

    def setUp(self):
        self.client.force_login(self.user)
        self.connection = a_plex_connection(self.user)

    def sign_in(self, **sent):
        with (
            patch.object(PlexAccount, "open_pin", return_value=("1111", "server-code")) as asked,
            patch.object(tasks.link_plex, "apply_async"),
        ):
            response = self.client.post(reverse("plex_sign_in", args=[self.connection.pk]), sent)
        return response, asked

    def test_a_pin_the_browser_opened_is_used_and_plex_is_not_asked_again(self):
        response, asked = self.sign_in(plex_pin="4242", plex_code="il4rg44irjofombbp57jkwfo6")

        asked.assert_not_called()
        self.assertContains(response, "code=il4rg44irjofombbp57jkwfo6")
        self.connection.refresh_from_db()
        self.assertEqual(self.connection.pull_secret, "4242")

    def test_anything_else_sent_is_ignored_and_the_server_asks(self):
        for sent in (
            {"plex_pin": "42x", "plex_code": "abc"},
            {"plex_pin": "4242", "plex_code": "A&B"},
            {"plex_pin": "4242"},
            {"plex_pin": "1" * 21, "plex_code": "abc"},
            {"plex_pin": "4242", "plex_code": "ABC"},
            {"plex_pin": "4242", "plex_code": "a" * 33},
        ):
            with self.subTest(sent=sent):
                MediaServerConnection.objects.filter(pk=self.connection.pk).update(
                    pull_secret="", pull_code="", pull_code_at=None
                )
                response, asked = self.sign_in(**sent)

                asked.assert_called_once()
                self.assertContains(response, "code=server-code")

    def test_the_form_says_who_to_open_it_as_and_the_page_may_reach_plex(self):
        response = self.client.get(PLEX_PAGE)

        self.assertContains(response, f'data-plex-client="{plex.client_id_for(self.user)}"')
        self.assertContains(response, f'data-plex-client="{client_id_for(self.user)}"')
        self.assertContains(response, "imports/plex_sign_in.js")
        self.assertIn("https://plex.tv", response["Content-Security-Policy"])
