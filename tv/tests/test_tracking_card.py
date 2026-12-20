"""What the tracking card offers, and where on the card it offers it."""

from datetime import timedelta

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from fedi.models import FediActivity
from moviebuff.shelf_rows import CORRECTION_WINDOW
from tv.models import TvEpisode, TvProgress, TvSeason, TvShow, TvWatch, TvWatchlist, subject_field
from tv.selectors import in_watchlist, progress_state
from tv.services.progress import set_progress
from tv.services.viewings import quick_watch, set_watched
from tv.services.watchlist import set_watchlist


class TrackingCardTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user("member", password="pass-for-tests")
        cls.show = TvShow.objects.create(
            tmdb_id=1, title="Show", first_air_date=timezone.localdate()
        )
        cls.season = TvSeason.objects.create(show=cls.show, season_number=1, episode_count=3)
        for number in (1, 2, 3):
            TvEpisode.objects.create(
                season=cls.season, episode_number=number, air_date=timezone.localdate()
            )

    def setUp(self):
        self.client.force_login(self.user)

    def card(self):
        return self.client.get(self.show.get_absolute_url()).content.decode()

    def test_a_standing_is_named_even_when_there_is_none(self):
        # The control says where a member stands, so it has to say something in
        # the one state where it would otherwise vanish.
        body = self.card()
        self.assertIn("state-untracked", body)
        self.assertIn("Not started", body)

    def test_the_ways_to_change_a_standing_live_in_the_menu(self):
        body = self.card()
        self.assertIn("menu-disclosure", body)
        self.assertIn("Start watching", body)

    def test_nothing_unstarted_is_offered_a_way_to_give_up_on_it(self):
        # Moving the standings into a menu is no licence to offer one nobody
        # holds: there is no run to abandon before there is a run.
        self.assertNotIn("Give up on it", self.card())

    def test_a_run_under_way_is_offered_the_way_out_and_the_way_back(self):
        set_progress(self.user, self.show, "watching")
        body = self.card()
        self.assertIn("state-watching", body)
        self.assertIn("Give up on it", body)
        # Saying something else and saying nothing at all are different things,
        # and the second is the one that needs a divider in front of it.
        self.assertIn("Clear your tracking", body)
        self.assertIn("dropdown-divider", body)
        self.assertNotIn("Start watching", body)

    def test_a_series_given_up_on_is_offered_the_way_back(self):
        set_progress(self.user, self.show, "dropped")
        body = self.card()
        self.assertIn("state-dropped", body)
        self.assertIn("Resume watching", body)
        self.assertNotIn("Give up on it", body)
        # A season reads as its series and takes the series back up, ticked under way or not.
        url = reverse("tv_set_progress", args=["season", self.season.id])
        for ticked in (False, True):
            with self.subTest(ticked=ticked):
                if ticked:
                    quick_watch(self.user, self.season.episodes.get(episode_number=1))
                    response = self.client.post(url, {"state": TvProgress.DROPPED})
                    self.assertRedirects(response, self.season.get_absolute_url())
                page = self.client.get(self.season.get_absolute_url()).content.decode()
                self.assertIn("state-dropped", page)
                self.assertIn("Resume watching", page)
                self.assertNotIn("Start watching", page)
                self.assertNotIn("Give up", page)

                response = self.client.post(url, {"state": TvProgress.WATCHING})
                self.assertRedirects(response, self.season.get_absolute_url())
                self.assertEqual(progress_state(self.user, self.show), TvProgress.WATCHING)

    def test_a_watched_series_is_offered_no_run_to_be_in(self):
        # Watched is not a stage of a run; the only move left is to take it back.
        set_watched(self.user, self.show, episodes_watched=list(self.season.episodes.all()))
        for subject in (self.show, self.season):
            with self.subTest(level=subject_field(subject)):
                body = self.client.get(subject.get_absolute_url()).content.decode()
                self.assertIn("Remove from watched", body)
                self.assertNotIn("Give up", body)
                self.assertNotIn("Clear your tracking", body)

    def test_a_series_marked_watched_but_not_ticked_through_can_be_given_up_on(self):
        # Nothing known to be out under it is nothing ticked through.
        unread = TvShow.objects.create(
            tmdb_id=3, title="Unread", first_air_date=timezone.localdate()
        )
        set_watched(self.user, unread)
        self.assertIn("Give up on it", self.client.get(unread.get_absolute_url()).content.decode())
        # Claimed whole with nothing to pick, then one episode ticked of three.
        set_watched(self.user, self.show, rating=3.5)
        quick_watch(self.user, self.season.episodes.get(episode_number=1))
        body = self.card()
        self.assertIn("state-watched", body)
        self.assertIn("Give up on it", body)
        # Only a whole series is given up on, from a season's page too.
        season_page = self.client.get(self.season.get_absolute_url()).content.decode()
        self.assertIn("state-watched", season_page)
        self.assertIn("Give up on the series", season_page)

        url = reverse("tv_set_progress", args=["season", self.season.id])
        response = self.client.post(url, {"state": TvProgress.DROPPED})
        self.assertRedirects(response, self.season.get_absolute_url())
        self.assertNotEqual(progress_state(self.user, self.season), TvProgress.DROPPED)
        body = self.card()
        self.assertIn("state-dropped", body)
        self.assertIn("Resume watching", body)
        self.assertNotIn("Give up on it", body)
        standing = TvProgress.objects.live().get(user=self.user, show=self.show)
        self.assertIsNotNone(standing.activity)
        viewing = TvWatch.objects.get(user=self.user, show=self.show)
        self.assertEqual(viewing.rating, 3.5)

    def test_the_two_axes_are_two_chips_and_not_a_paragraph(self):
        set_progress(self.user, self.show, "watching")
        set_watchlist(self.user, self.show)
        body = self.card()
        self.assertIn("state-watching", body)
        self.assertIn("state-watchlist", body)
        self.assertIn("Take it off your watchlist", body)
        self.assertNotIn("still on your watchlist", body)

    def test_nothing_unaired_is_offered_a_standing_to_be_in(self):
        later = timezone.localdate() + timedelta(days=30)
        unaired = TvShow.objects.create(tmdb_id=2, title="Later", first_air_date=later)
        TvSeason.objects.create(show=unaired, season_number=1, episode_count=1)
        body = self.client.get(unaired.get_absolute_url()).content.decode()
        self.assertIn("state-untracked", body)
        self.assertNotIn("Start watching", body)
        self.assertNotIn("Give up on it", body)
        # Meaning to watch it is exactly what one does with something still to come.
        self.assertIn("Add to watchlist", body)


class RetractionTests(TestCase):
    """What a shelf asks before it lets go of something that was published."""

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user("member", password="pass-for-tests")
        cls.show = TvShow.objects.create(
            tmdb_id=1, title="Show", first_air_date=timezone.localdate()
        )
        TvSeason.objects.create(show=cls.show, season_number=1, episode_count=2)

    def setUp(self):
        self.client.force_login(self.user)

    def age_out(self, entry, note="https://example.com/notes/1"):
        """Make a row old enough, and published enough, to be worth asking about."""
        column = "added_date" if hasattr(entry, "added_date") else "updated_at"
        long_ago = timezone.now() - CORRECTION_WINDOW - timedelta(minutes=1)
        type(entry).objects.filter(pk=entry.pk).update(**{column: long_ago, "ap_object_id": note})
        # The hour runs from the post, where there is one.
        FediActivity.objects.filter(pk=entry.activity_id).update(created_at=long_ago)
        entry.refresh_from_db()
        return entry

    def confirm_url(self, axis):
        return reverse("tv_retract", args=[axis, "show", self.show.id])

    def test_a_fresh_gesture_is_never_worth_a_question(self):
        set_watchlist(self.user, self.show)
        self.assertEqual(self.client.get(self.confirm_url("watchlist")).status_code, 404)

    def test_a_gesture_that_carries_no_note_is_never_worth_a_question(self):
        # A row an import wrote, or one older than federation itself: there is no
        # post to decide about, so the question would be a page about nothing.
        entry = set_watchlist(self.user, self.show)
        TvWatchlist.objects.filter(pk=entry.pk).update(
            added_date=timezone.now() - CORRECTION_WINDOW - timedelta(minutes=1),
            ap_object_id="",
        )
        self.assertEqual(self.client.get(self.confirm_url("watchlist")).status_code, 404)

    def test_an_old_published_gesture_asks_about_its_post(self):
        self.age_out(set_watchlist(self.user, self.show))
        response = self.client.get(self.confirm_url("watchlist"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "keep the post")
        self.assertContains(response, "delete the post")

    def test_keeping_the_post_moves_the_shelf_and_leaves_the_row_as_history(self):
        # The series' chip takes off the series, or every season listed in its stead.
        TvSeason.objects.create(show=self.show, season_number=2, episode_count=2)
        seasons = list(self.show.seasons.order_by("season_number"))
        for listed, named in (
            ([self.show], "Take Show off"),
            (seasons, "Take Show · Seasons 1, 2 off"),
        ):
            with self.subTest(named=named):
                entries = [
                    self.age_out(set_watchlist(self.user, subject), f"https://example.com/n/{n}")
                    for n, subject in enumerate(listed)
                ]

                question = self.client.get(self.confirm_url("watchlist"))
                self.client.post(self.confirm_url("watchlist"), {"keep": "1"})

                self.assertContains(question, named)
                for entry in entries:
                    entry.refresh_from_db()
                    self.assertIsNotNone(entry.removed_at)
                self.assertFalse(TvWatchlist.objects.live().filter(user=self.user).exists())
                self.assertFalse(in_watchlist(self.user, self.show))

    def test_asking_for_the_post_to_go_destroys_the_row_with_it(self):
        entry = self.age_out(set_watchlist(self.user, self.show))
        self.client.post(self.confirm_url("watchlist"), {"forget": "1"})
        self.assertFalse(TvWatchlist.objects.filter(pk=entry.pk).exists())

    def test_the_standing_asks_on_its_own_axis(self):
        self.age_out(set_progress(self.user, self.show, "watching"))
        response = self.client.get(self.confirm_url("progress"))
        self.assertEqual(response.status_code, 200)
        self.client.post(self.confirm_url("progress"), {"keep": "1"})
        row = TvProgress.objects.get(user=self.user, show=self.show, removed_at__isnull=False)
        self.assertEqual(row.state, "watching")

    def test_the_card_sends_an_old_gesture_to_the_question(self):
        self.age_out(set_watchlist(self.user, self.show))
        body = self.client.get(self.show.get_absolute_url()).content.decode()
        self.assertIn(self.confirm_url("watchlist"), body)

    def test_an_unknown_shelf_is_not_a_shelf(self):
        self.assertEqual(
            self.client.get(
                reverse("tv_retract", args=["bogus", "show", self.show.id])
            ).status_code,
            404,
        )


class CountedStandingTests(TestCase):
    """A standing nobody typed is not a standing anybody can take back."""

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user("member", password="pass-for-tests")
        cls.show = TvShow.objects.create(
            tmdb_id=1, title="Show", first_air_date=timezone.localdate()
        )
        cls.season = TvSeason.objects.create(show=cls.show, season_number=1, episode_count=3)
        cls.episodes = [
            TvEpisode.objects.create(
                season=cls.season, episode_number=number, air_date=timezone.localdate()
            )
            for number in (1, 2, 3)
        ]

    def setUp(self):
        self.client.force_login(self.user)

    def card(self):
        return self.client.get(self.show.get_absolute_url()).content.decode()

    def standing_menu(self):
        """The tracking chip's own menu, sliced out of the page."""
        return self.card().split("standing-menu", 1)[1].split("</details>", 1)[0]

    def test_a_counted_standing_is_offered_no_way_to_be_cleared(self):
        quick_watch(self.user, self.episodes[0])
        body = self.card()
        # The count put the series under way, and says so.
        self.assertEqual(progress_state(self.user, self.show), "watching")
        self.assertIn("state-watching", body)
        self.assertNotIn("Clear your tracking", body)

    def test_no_rule_is_drawn_with_nothing_under_it(self):
        # The divider separates moving to a standing from taking one back. With
        # nothing to take back there is nothing to separate.
        quick_watch(self.user, self.episodes[0])
        self.assertNotIn("dropdown-divider", self.standing_menu())

    def test_a_typed_standing_is_still_offered_the_way_out(self):
        # The count agreeing with the member changes nothing: the sentence is
        # theirs, and taking it back is theirs.
        set_progress(self.user, self.show, "watching")
        quick_watch(self.user, self.episodes[0])
        self.assertIn("Clear your tracking", self.card())
        self.assertIn("dropdown-divider", self.standing_menu())

    def test_clearing_says_what_the_ticks_still_say(self):
        # The badge does not move — the member's "watching" leaves and the
        # count's takes its place — so the page has to say so in words.
        set_progress(self.user, self.show, "watching")
        quick_watch(self.user, self.episodes[0])
        response = self.client.post(
            reverse("tv_clear_progress", args=["show", self.show.id]), follow=True
        )
        self.assertEqual(progress_state(self.user, self.show), "watching")
        self.assertContains(response, "The episodes you ticked still count")

    def test_clearing_with_nothing_ticked_says_only_that(self):
        set_progress(self.user, self.show, "watching")
        response = self.client.post(
            reverse("tv_clear_progress", args=["show", self.show.id]), follow=True
        )
        self.assertIsNone(progress_state(self.user, self.show))
        self.assertContains(response, "Your tracking is cleared.")
        self.assertNotContains(response, "The episodes you ticked still count")
