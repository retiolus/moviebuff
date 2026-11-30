"""Where a member stands in a series, as far as spoiling it goes."""

from datetime import timedelta

from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from fedi.models import FediActivity
from tv.models import TvEpisode, TvSeason, TvShow, TvWatch
from tv.services.progress import set_progress
from tv.services.viewings import quick_watch, set_watched
from tv.services.watchlist import set_watchlist
from tv.spoilers import positions
from tv.tests.factories import rewritten


class PositionsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("alice", password="pwd")
        cls.show = TvShow.objects.create(tmdb_id=1, title="The Leftovers")
        aired = timezone.localdate() - timedelta(days=30)
        cls.seasons = {}
        for number, held in ((0, 2), (1, 3), (2, 3), (3, 3)):
            season = TvSeason.objects.create(
                show=cls.show, season_number=number, episode_count=held
            )
            for n in range(1, held + 1):
                TvEpisode.objects.create(season=season, episode_number=n, air_date=aired)
            cls.seasons[number] = season

    def episode(self, season, number):
        return self.seasons[season].episodes.get(episode_number=number)

    def position(self):
        return positions(self.user).get(self.show.id)

    def test_a_series_nobody_means_to_see_is_not_guarded(self):
        self.assertIsNone(self.position())

    def test_a_series_on_the_watchlist_is_guarded_from_its_first_episode(self):
        set_watchlist(self.user, self.show)

        position = self.position()
        self.assertTrue(position.is_behind(1, 1))
        self.assertEqual(position.label, "")

    def test_a_season_on_the_watchlist_guards_its_series(self):
        set_watchlist(self.user, self.seasons[2])

        self.assertTrue(self.position().is_behind(2, 1))

    def test_what_comes_after_the_furthest_episode_is_ahead(self):
        quick_watch(self.user, self.episode(2, 2))

        position = self.position()
        self.assertTrue(position.is_behind(2, 3))
        self.assertTrue(position.is_behind(3, 1))
        self.assertEqual(position.label, "S02E02")

    def test_an_episode_skipped_on_the_way_is_not_ahead(self):
        quick_watch(self.user, self.episode(2, 2))

        self.assertFalse(self.position().is_behind(1, 2))

    def test_a_season_is_ahead_until_the_member_is_past_it(self):
        quick_watch(self.user, self.episode(2, 2))

        position = self.position()
        self.assertFalse(position.is_behind(1))
        self.assertTrue(position.is_behind(2))

    def test_a_season_seen_to_the_end_is_not_ahead(self):
        for n in (1, 2, 3):
            quick_watch(self.user, self.episode(2, n))

        self.assertFalse(self.position().is_behind(2))

    def test_the_series_itself_is_never_ahead(self):
        set_watchlist(self.user, self.show)

        self.assertFalse(self.position().is_behind(None))

    def test_a_special_is_ahead_until_it_is_seen(self):
        quick_watch(self.user, self.episode(3, 3))
        quick_watch(self.user, self.episode(0, 1))

        position = self.position()
        self.assertFalse(position.is_behind(0, 1))
        self.assertTrue(position.is_behind(0, 2))

    def test_a_series_seen_to_the_end_is_not_guarded(self):
        set_progress(self.user, self.show, "watched")
        set_watchlist(self.user, self.show)

        self.assertIsNone(self.position())

    def test_a_dropped_series_is_not_guarded(self):
        set_progress(self.user, self.show, "dropped")

        self.assertIsNone(self.position())

    def test_a_season_marked_watched_without_ticks_is_where_the_member_is(self):
        set_watchlist(self.user, self.show)
        set_progress(self.user, self.seasons[2], "watched")

        position = self.position()
        self.assertFalse(position.is_behind(1, 2))
        self.assertFalse(position.is_behind(2, 3))
        self.assertTrue(position.is_behind(3, 1))
        self.assertEqual(position.where(), {"season": 2})

    def test_an_episode_logged_past_the_last_season_finished_is_where_they_are(self):
        set_progress(self.user, self.seasons[1], "watched")
        quick_watch(self.user, self.episode(2, 2))

        self.assertEqual(self.position().where(), {"at": "S02E02"})

    def test_a_guest_is_guarded_on_nothing(self):
        self.assertEqual(positions(AnonymousUser()), {})


class SubjectPageSpoilerTests(TestCase):
    """The reviews on an episode's own page are folded for a reader not there yet."""

    @classmethod
    def setUpTestData(cls):
        cls.reader = get_user_model().objects.create_user("alice", password="pwd")
        cls.writer = get_user_model().objects.create_user("bob", password="pwd")
        cls.show = TvShow.objects.create(tmdb_id=1399, title="Game of Thrones")
        cls.season = TvSeason.objects.create(show=cls.show, season_number=1, episode_count=10)
        cls.first = TvEpisode.objects.create(season=cls.season, episode_number=1)
        cls.ninth = TvEpisode.objects.create(season=cls.season, episode_number=9)
        TvWatch.objects.create(
            user=cls.writer, episode=cls.ninth, watched_date=timezone.now(), review="Ned!"
        )

    def setUp(self):
        self.client.force_login(self.reader)

    def page(self):
        return self.client.get(self.ninth.get_absolute_url())

    def test_a_review_of_an_episode_ahead_is_folded(self):
        quick_watch(self.reader, self.first)

        page = self.page().content.decode()

        folded = page.index('<details class="activity-spoiler mb-1">')
        self.assertIn("you are at S01E01", page[folded:])
        self.assertLess(folded, page.index("Ned!"))
        self.assertLess(page.index("Ned!"), page.index("</details>", folded))

    def test_a_review_of_an_episode_behind_is_open(self):
        quick_watch(self.reader, self.ninth)

        self.assertNotContains(self.page(), "activity-spoiler")

    def test_a_reader_who_follows_nothing_of_the_series_reads_it_open(self):
        self.assertNotContains(self.page(), "activity-spoiler")


class ReviewMarkedAsSpoilerTests(TestCase):
    """An author can say their own review gives the episode away."""

    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("alice", password="pwd")
        cls.show = TvShow.objects.create(tmdb_id=1396, title="Breaking Bad")
        cls.season = TvSeason.objects.create(show=cls.show, season_number=1, episode_count=1)
        cls.episode = TvEpisode.objects.create(season=cls.season, episode_number=1)

    def setUp(self):
        self.client.force_login(self.user)

    def mark(self, **fields):
        return self.client.post(
            reverse("tv_mark_watched", args=["season", self.season.id]),
            {"watched_date": "2026-08-13", "episode": [self.episode.id], **fields},
        )

    def log(self, **fields):
        return self.client.post(
            reverse("tv_log", args=["episode", self.episode.id]),
            {"watched_date": "2026-08-13", **fields},
        )

    def test_marking_a_season_keeps_the_spoiler_box(self):
        self.mark(review="Walt!", spoiler="on")

        self.assertTrue(TvWatch.objects.get(user=self.user, season=self.season).spoiler)

    def test_logging_an_episode_keeps_the_spoiler_box(self):
        self.log(review="Walt!", spoiler="on")

        self.assertTrue(TvWatch.objects.get(user=self.user, episode=self.episode).spoiler)

    def test_a_spoiler_with_no_words_is_no_spoiler(self):
        self.log(review="", spoiler="on")

        self.assertFalse(TvWatch.objects.get(user=self.user, episode=self.episode).spoiler)

    def test_the_box_is_offered_ticked_when_it_was(self):
        self.mark(review="Walt!", spoiler="on")

        response = self.client.get(reverse("tv_log", args=["season", self.season.id]))

        self.assertRegex(response.content.decode(), r'<input[^>]*name="spoiler"[^>]*checked')


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class SpoilerOnTheWireTests(TestCase):
    """A review its author marked as a spoiler travels under a content warning."""

    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("alice", password="pwd")
        cls.show = TvShow.objects.create(tmdb_id=1396, title="Breaking Bad")
        cls.season = TvSeason.objects.create(show=cls.show, season_number=1)
        cls.episode = TvEpisode.objects.create(
            season=cls.season, episode_number=9, name="Ozymandias"
        )

    def note(self):
        activity = FediActivity.objects.filter(actor=self.user.fediactor).latest("created_at")
        return activity.payload["object"], activity

    def test_the_note_is_folded_under_what_it_spoils(self):
        set_watched(self.user, self.episode, review="Walt!", spoiler=True)

        note, activity = self.note()
        # By number: the warning is read before the note is opened, and an
        # episode's title can give it away on its own.
        self.assertEqual(note["summary"], "Spoiler: Breaking Bad S01E09")
        self.assertIs(note["sensitive"], True)
        self.assertEqual(activity.payload["@context"][1]["sensitive"], "as:sensitive")

    def test_a_review_not_marked_carries_no_warning(self):
        set_watched(self.user, self.episode, review="Walt!")

        note, _activity = self.note()
        self.assertNotIn("summary", note)
        self.assertNotIn("sensitive", note)

    def test_unticking_the_box_updates_the_note_without_its_warning(self):
        set_watched(self.user, self.episode, review="Walt!", spoiler=True)
        watch = TvWatch.objects.get(user=self.user, episode=self.episode)

        rewritten(watch, spoiler=False)

        note, activity = self.note()
        self.assertEqual(activity.type, "Update")
        self.assertNotIn("summary", note)

    def test_other_readers_see_it_folded_on_the_episode_page(self):
        set_watched(self.user, self.episode, review="Walt!", spoiler=True)
        self.client.force_login(get_user_model().objects.create_user("bob", password="pwd"))

        response = self.client.get(self.episode.get_absolute_url())

        self.assertContains(response, "Marked as a spoiler by its author")

    def test_the_author_reads_their_own_review_open(self):
        set_watched(self.user, self.episode, review="Walt!", spoiler=True)
        self.client.force_login(self.user)

        response = self.client.get(self.episode.get_absolute_url())

        self.assertNotContains(response, "Marked as a spoiler by its author")
        self.assertContains(response, 'title="Marked as a spoiler"')
