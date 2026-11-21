"""A series entry is read, and sent, only as far as its author chose.

A season, an episode, an evening of episodes and the standing they add up to
each carry one of the four degrees. A tick takes the account's default; a
standing counted from viewings is as visible as they let it be; and narrowing
one takes along whatever it ticked, or withdraws the evening that told of it.
"""

from unittest.mock import patch
from urllib.parse import urlparse

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from fedi.audience import AS_PUBLIC
from fedi.models import FediActivity
from fedi.services.standings import shelf_items
from notifications.tests.harness import a_member
from tv.models import TvEpisode, TvProgress, TvSeason, TvShow, TvWatch, TvWatchSession
from tv.services.progress import set_progress
from tv.services.viewings import quick_watch, set_watched, tick_episodes


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class ASeriesEntryTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.alice = a_member("alice", default_visibility="direct")
        cls.show = TvShow.objects.create(tmdb_id=10, title="Severance")
        cls.season = TvSeason.objects.create(show=cls.show, season_number=1, episode_count=2)
        cls.episodes = [
            TvEpisode.objects.create(season=cls.season, episode_number=n) for n in (1, 2)
        ]

    def setUp(self):
        delivery = patch("fedi.tasks.deliver_activity.delay")
        delivery.start()
        self.addCleanup(delivery.stop)

    def defaults_to(self, visibility):
        profile = self.alice.userprofile
        profile.default_visibility = visibility
        profile.save()

    def test_marking_a_season_says_who_it_is_for(self):
        watch = set_watched(
            self.alice,
            self.season,
            episodes_watched=self.episodes,
            watched_date=timezone.now(),
            visibility="followers",
        )

        self.assertEqual(watch.visibility, "followers")

    def test_a_tick_takes_the_default_and_the_standing_it_counts_follows_it(self):
        quick_watch(self.alice, self.episodes[0])

        progress = TvProgress.objects.get(season=self.season)
        self.assertTrue(progress.derived)
        self.assertEqual(progress.visibility, "direct")

    def test_a_standing_under_way_is_as_visible_as_the_widest_viewing_under_it(self):
        TvEpisode.objects.create(season=self.season, episode_number=3)
        quick_watch(self.alice, self.episodes[0])

        set_watched(
            self.alice,
            self.episodes[1],
            watched_date=timezone.now(),
            rating=4.0,
            visibility="public",
        )

        self.assertEqual(TvProgress.objects.get(season=self.season).visibility, "public")

    def test_a_finished_one_is_as_visible_as_the_narrowest_episode(self):
        quick_watch(self.alice, self.episodes[0])

        set_watched(
            self.alice,
            self.episodes[1],
            watched_date=timezone.now(),
            rating=4.0,
            visibility="public",
        )

        progress = TvProgress.objects.get(season=self.season)
        self.assertEqual(progress.state, TvProgress.WATCHED)
        self.assertEqual(progress.visibility, "direct")

    def test_a_standing_typed_over_a_count_is_addressed_as_the_member_says(self):
        set_watched(
            self.alice,
            self.episodes[0],
            watched_date=timezone.now(),
            rating=4.0,
            visibility="public",
        )

        set_progress(self.alice, self.season, TvProgress.DROPPED)

        self.assertEqual(TvProgress.objects.get(season=self.season).visibility, "direct")

    def stranger_sees(self):
        stranger = get_user_model().objects.filter(username="carol").first() or a_member("carol")
        self.client.force_login(stranger)
        page = self.client.get(reverse("actor", args=["alice"]) + "?tab=watched&view=posters")
        return "Severance" in page.content.decode()

    def test_a_season_kept_to_its_author_takes_the_episodes_it_ticks_with_it(self):
        self.defaults_to("public")

        set_watched(
            self.alice,
            self.season,
            episodes_watched=self.episodes,
            watched_date=timezone.now(),
            visibility="direct",
        )

        self.assertEqual(set(TvWatch.objects.values_list("visibility", flat=True)), {"direct"})
        self.assertEqual(set(TvProgress.objects.values_list("visibility", flat=True)), {"direct"})
        # Not even for a moment: a standing counted from public ticks would have
        # gone out to every follower before being taken back.
        self.assertEqual(set(FediActivity.objects.values_list("visibility", flat=True)), {"direct"})
        self.assertEqual(shelf_items(self.alice, "watched"), [])
        self.assertFalse(self.stranger_sees())

    def test_a_series_with_nothing_to_tick_is_kept_to_its_author_too(self):
        self.defaults_to("public")
        unopened = TvShow.objects.create(tmdb_id=11, title="Pluribus")

        set_watched(self.alice, unopened, watched_date=timezone.now(), visibility="direct")

        self.assertEqual(TvProgress.objects.get(show=unopened).visibility, "direct")

    def test_and_one_moved_there_afterwards_takes_them_along(self):
        set_watched(
            self.alice,
            self.season,
            episodes_watched=self.episodes,
            watched_date=timezone.now(),
            visibility="public",
        )
        self.assertTrue(self.stranger_sees())

        set_watched(self.alice, self.season, watched_date=timezone.now(), visibility="direct")

        episodes = TvWatch.objects.filter(episode__isnull=False)
        self.assertEqual(set(episodes.values_list("visibility", flat=True)), {"direct"})
        self.assertEqual(TvProgress.objects.get(season=self.season).visibility, "direct")
        self.assertFalse(self.stranger_sees())

    def an_evening_of_two(self):
        self.defaults_to("public")
        first = quick_watch(self.alice, self.episodes[0])
        second = quick_watch(self.alice, self.episodes[1])
        self.assertEqual(first.session_id, second.session_id)
        return first, second

    def test_an_episode_kept_to_its_author_leaves_the_evening_it_was_ticked_in(self):
        first, second = self.an_evening_of_two()

        set_watched(self.alice, self.episodes[1], watched_date=timezone.now(), visibility="direct")

        second.refresh_from_db()
        first.refresh_from_db()
        self.assertIsNone(second.session_id)
        self.assertIsNotNone(first.session_id)

    def test_and_so_does_one_narrowed_from_its_log_form(self):
        first, second = self.an_evening_of_two()
        self.client.force_login(self.alice)

        self.client.post(
            reverse("tv_edit_watch", args=[second.id]),
            {"watched_date": "2026-10-20", "visibility": "direct"},
        )

        second.refresh_from_db()
        self.assertEqual(second.visibility, "direct")
        self.assertIsNone(second.session_id)

    def test_an_evening_ends_when_the_account_s_default_moves(self):
        first = quick_watch(self.alice, self.episodes[0])
        self.defaults_to("followers")

        second = quick_watch(self.alice, self.episodes[1])

        first.session.refresh_from_db()
        self.assertNotEqual(second.session_id, first.session_id)
        self.assertIsNotNone(first.session.closed_at)
        self.assertEqual(second.session.visibility, "followers")

    def season_watch(self):
        return TvWatch.objects.get(season=self.season)

    def test_a_season_ticked_in_one_go_and_narrowed_later_takes_its_episodes_along(self):
        self.defaults_to("public")
        quick_watch(self.alice, self.season)
        self.client.force_login(self.alice)

        self.client.post(
            reverse("tv_edit_watch", args=[self.season_watch().id]),
            {"watched_date": "2026-10-20", "visibility": "direct"},
        )

        episodes = TvWatch.objects.filter(episode__isnull=False)
        self.assertEqual(set(episodes.values_list("visibility", flat=True)), {"direct"})
        self.assertEqual(set(TvProgress.objects.values_list("visibility", flat=True)), {"direct"})
        self.assertEqual(shelf_items(self.alice, "watched"), [])

    def test_a_watched_declared_over_nothing_follows_the_viewing_it_rides_with(self):
        self.defaults_to("public")
        unopened = TvShow.objects.create(tmdb_id=11, title="Pluribus")
        set_watched(self.alice, unopened, watched_date=timezone.now(), visibility="public")

        set_watched(self.alice, unopened, watched_date=timezone.now(), visibility="direct")

        self.assertEqual(TvProgress.objects.get(show=unopened).visibility, "direct")
        self.assertEqual(shelf_items(self.alice, "watched"), [])

    def test_an_episode_with_a_note_of_its_own_keeps_its_audience_under_a_narrowed_season(self):
        own = set_watched(
            self.alice, self.episodes[0], watched_date=timezone.now(), visibility="public"
        )
        own.refresh_from_db()
        note = own.activity

        set_watched(
            self.alice,
            self.season,
            episodes_watched=self.episodes,
            watched_date=timezone.now(),
            visibility="direct",
        )

        own.refresh_from_db()
        note.refresh_from_db()
        self.assertEqual(own.visibility, "public")
        self.assertEqual((note.type, note.visibility, note.deleted_at), ("Create", "public", None))

    def test_nor_does_a_re_marked_season_widen_one_narrowed_on_its_own(self):
        set_watched(
            self.alice,
            self.season,
            episodes_watched=self.episodes,
            watched_date=timezone.now(),
            visibility="public",
        )
        narrowed = TvWatch.objects.get(episode=self.episodes[1])
        self.client.force_login(self.alice)
        self.client.post(
            reverse("tv_edit_watch", args=[narrowed.id]),
            {"watched_date": "2026-10-20", "visibility": "direct"},
        )

        set_watched(
            self.alice,
            self.season,
            episodes_watched=self.episodes,
            watched_date=timezone.now(),
            fill_only=True,
        )

        narrowed.refresh_from_db()
        self.assertEqual(narrowed.visibility, "direct")

    def test_an_evening_of_one_episode_narrowed_afterwards_is_taken_back(self):
        self.defaults_to("public")
        tick = quick_watch(self.alice, self.episodes[0])
        evening = TvWatchSession.objects.get()
        note = evening.activity
        self.client.force_login(self.alice)

        self.client.post(
            reverse("tv_edit_watch", args=[tick.id]),
            {"watched_date": "2026-10-20", "visibility": "direct"},
        )

        note.refresh_from_db()
        self.assertEqual(note.type, "Delete")
        self.assertEqual(note.payload["to"], [AS_PUBLIC])
        self.client.logout()
        fetched = self.client.get(
            urlparse(evening.ap_object_id).path, HTTP_ACCEPT="application/activity+json"
        )
        self.assertEqual(fetched.status_code, 404)

    def test_an_evening_in_public_does_not_tell_of_a_season_finished_in_private(self):
        third = TvEpisode.objects.create(season=self.season, episode_number=3)
        quick_watch(self.alice, self.episodes[0])
        self.defaults_to("public")

        quick_watch(self.alice, self.episodes[1])
        quick_watch(self.alice, third)

        self.assertEqual(TvProgress.objects.get(season=self.season).state, TvProgress.WATCHED)
        evening = TvWatchSession.objects.get(visibility="public")
        note = evening.activity.payload["object"]
        self.assertNotEqual(note["watchState"], "complete")
        self.assertNotIn("Finished", note["content"])

    def test_nor_does_an_episode_s_own_note_say_where_a_private_standing_is(self):
        set_progress(self.alice, self.season, TvProgress.DROPPED)

        own = set_watched(
            self.alice,
            self.episodes[0],
            watched_date=timezone.now(),
            rating=4.0,
            visibility="public",
        )

        own.refresh_from_db()
        self.assertNotEqual(own.activity.payload["object"]["tv"].get("stands"), "dropped")

    def test_closing_an_evening_says_nothing_more_about_it(self):
        self.defaults_to("public")
        quick_watch(self.alice, self.episodes[0])
        first = TvWatchSession.objects.get()
        self.client.force_login(self.alice)
        self.client.post(
            reverse("delete_activity", args=["alice"]),
            {"note_id": first.ap_object_id},
        )
        self.defaults_to("followers")

        quick_watch(self.alice, self.episodes[1])

        first.refresh_from_db()
        self.assertIsNotNone(first.closed_at)
        self.assertFalse(
            FediActivity.objects.filter(
                type__in=("Create", "Update"), visibility="public", deleted_at__isnull=True
            ).exists()
        )

    def take_down(self, run):
        self.client.force_login(self.alice)
        self.client.post(reverse("delete_activity", args=["alice"]), {"note_id": run.ap_object_id})

    def live_public_notes(self):
        return FediActivity.objects.filter(
            type__in=("Create", "Update"), visibility="public", deleted_at__isnull=True
        )

    def test_an_evening_taken_down_says_nothing_more_as_its_episodes_move(self):
        self.an_evening_of_two()
        self.take_down(TvWatchSession.objects.get())

        set_watched(self.alice, self.episodes[0], watched_date=timezone.now(), rating=3.0)

        self.assertEqual(
            list(self.live_public_notes().values_list("payload__object__tv__type", flat=True)),
            ["episode"],
        )

    def test_nor_does_the_next_episode_of_the_same_evening_bring_it_back(self):
        self.defaults_to("public")
        quick_watch(self.alice, self.episodes[0])
        first = TvWatchSession.objects.get()
        self.take_down(first)

        quick_watch(self.alice, self.episodes[1])

        first.refresh_from_db()
        self.assertIsNotNone(first.closed_at)
        notes = self.live_public_notes()
        self.assertEqual(notes.count(), 1)
        self.assertEqual(notes.get().payload["object"]["tv"]["episode_number"], 2)

    def test_an_evening_emptied_by_a_grade_is_taken_back_once_the_episode_narrows(self):
        self.defaults_to("public")
        tick = quick_watch(self.alice, self.episodes[0])
        note = TvWatchSession.objects.get().activity
        set_watched(self.alice, self.episodes[0], watched_date=timezone.now(), rating=4.0)
        note.refresh_from_db()
        self.assertEqual(note.type, "Create")

        set_watched(
            self.alice,
            self.episodes[0],
            watched_date=tick.watched_date,
            rating=4.0,
            visibility="direct",
        )

        note.refresh_from_db()
        self.assertEqual(note.type, "Delete")
        self.assertEqual(note.payload["to"], [AS_PUBLIC])

    def test_but_an_evening_s_note_stays_when_the_episode_is_opened_wider(self):
        tick = quick_watch(self.alice, self.episodes[0])
        note = TvWatchSession.objects.get().activity
        set_watched(self.alice, self.episodes[0], watched_date=tick.watched_date, rating=4.0)

        set_watched(
            self.alice,
            self.episodes[0],
            watched_date=tick.watched_date,
            rating=4.0,
            visibility="public",
        )

        note.refresh_from_db()
        self.assertEqual((note.type, note.visibility), ("Create", "direct"))

    def test_an_episode_kept_from_its_readers_tells_them_the_series_is_under_way_and_no_more(self):
        quick_watch(self.alice, self.episodes[0])
        self.defaults_to("public")

        quick_watch(self.alice, self.episodes[1])

        evening = TvWatchSession.objects.get(visibility="public")
        self.assertEqual(evening.activity.payload["object"]["tv"]["stands"], "progress")

    def test_a_season_ticked_in_one_go_claims_none_ticked_before_it(self):
        tick_episodes(self.alice, [self.episodes[0]])

        quick_watch(self.alice, self.season)

        self.assertIsNone(TvWatch.objects.get(episode=self.episodes[0]).swept_by_id)
        self.assertIsNotNone(TvWatch.objects.get(episode=self.episodes[1]).swept_by_id)

    def test_nor_does_a_season_marked_in_the_picker_claim_one_with_a_note_of_its_own(self):
        own = set_watched(
            self.alice, self.episodes[0], watched_date=timezone.now(), visibility="public"
        )

        set_watched(
            self.alice,
            self.season,
            episodes_watched=self.episodes,
            watched_date=timezone.now(),
            visibility="public",
        )

        own.refresh_from_db()
        self.assertIsNone(own.swept_by_id)
