"""The watched picker writes what it is told and cleans up what it takes back."""

import datetime
from unittest.mock import patch

import requests
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from fedi.models import FediActivity
from tv.models import TvEpisode, TvSeason, TvShow, TvWatch
from tv.selectors import progress_state
from tv.services.viewings import set_watched


class MarkWatchedViewTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("alice", password="pwd")
        cls.show = TvShow.objects.create(tmdb_id=1396, title="Breaking Bad")
        cls.season = TvSeason.objects.create(show=cls.show, season_number=1, episode_count=2)
        cls.e1 = TvEpisode.objects.create(season=cls.season, episode_number=1)
        cls.e2 = TvEpisode.objects.create(season=cls.season, episode_number=2)

    def setUp(self):
        self.client.force_login(self.user)

    def _mark_season(self, episodes):
        return self.client.post(
            reverse("tv_mark_watched", args=["season", self.season.id]),
            {"watched_date": "2026-08-13", "episode": [e.id for e in episodes]},
        )

    def _watched_episode_ids(self):
        return set(
            TvWatch.objects.filter(user=self.user, episode__isnull=False).values_list(
                "episode_id", flat=True
            )
        )

    def test_marking_a_season_ticks_the_checked_episodes(self):
        response = self._mark_season([self.e1, self.e2])
        self.assertRedirects(response, self.season.get_absolute_url())
        self.assertEqual(self._watched_episode_ids(), {self.e1.id, self.e2.id})
        self.assertEqual(progress_state(self.user, self.season), "watched")

    def test_a_review_brought_longer_may_shrink_never_grow(self):
        set_watched(self.user, self.season, episodes_watched=[self.e1, self.e2], review="w" * 5000)

        def save(review):
            self.client.post(
                reverse("tv_mark_watched", args=["season", self.season.id]),
                {
                    "watched_date": "2026-08-13",
                    "episode": [self.e1.id, self.e2.id],
                    "review": review,
                },
            )
            return len(TvWatch.objects.get(user=self.user, season=self.season).review)

        self.assertEqual(save("w" * 5001), 5000)
        self.assertEqual(save("w" * 2500), 2500)
        self.assertEqual(save("w" * 2501), 2500)

    def test_clearing_an_episode_on_re_open_drops_its_tick(self):
        self._mark_season([self.e1, self.e2])
        self._mark_season([self.e1])
        self.assertEqual(self._watched_episode_ids(), {self.e1.id})

    def test_marking_a_show_ticks_its_checked_seasons_only(self):
        specials = TvSeason.objects.create(show=self.show, season_number=0, episode_count=1)
        special_episode = TvEpisode.objects.create(season=specials, episode_number=1)
        response = self.client.post(
            reverse("tv_mark_watched", args=["show", self.show.id]),
            {"watched_date": "2026-08-13", "season": ["1"]},  # specials left out
        )
        self.assertRedirects(response, self.show.get_absolute_url())
        self.assertEqual(self._watched_episode_ids(), {self.e1.id, self.e2.id})
        self.assertFalse(TvWatch.objects.filter(user=self.user, episode=special_episode).exists())
        self.assertEqual(progress_state(self.user, self.show), "watched")

    @override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
    @patch("connectors.tmdb_connector.TMDbConnector.get_tv_season_details")
    def test_clearing_every_box_offered_logs_and_posts_nothing(self, read_season):
        fresh = TvShow.objects.create(tmdb_id=1397, title="Fresh")
        TvSeason.objects.create(
            show=fresh, season_number=1, episode_count=3, air_date=datetime.date(2024, 4, 30)
        )
        cases = (
            ("show", self.show, "rate a season or an episode."),
            ("season", self.season, "rate an episode."),
            ("show", fresh, "rate a season or an episode."),
        )
        for level, subject, way_out in cases:
            with self.subTest(subject=str(subject)):
                response = self.client.post(
                    reverse("tv_mark_watched", args=[level, subject.id]),
                    {"watched_date": "2026-08-13", "rating": "4.0"},
                )
                self.assertContains(response, f"To rate only part of it, {way_out}")
                self.assertNotContains(response, "could not be saved")
                self.assertEqual(response.context["form"]["rating"].value(), "4.0")
                self.assertFalse(any(row["checked"] for row in response.context["children"]))
                self.assertFalse(TvWatch.objects.filter(user=self.user).exists())
                self.assertFalse(FediActivity.objects.exists())
        read_season.assert_not_called()

        response = self.client.post(
            reverse("tv_mark_watched", args=["season", self.season.id]),
            {"watched_date": "someday", "rating": "4.0"},
        )
        self.assertContains(response, "Tick what you watched.")
        self.assertIn("watched_date", response.context["form"].errors)
        self.assertContains(response, "could not be saved")

    def test_marking_a_show_with_nothing_to_offer_takes_the_member_at_their_word(self):
        show = TvShow.objects.create(tmdb_id=1397, title="No seasons yet")
        response = self.client.post(
            reverse("tv_mark_watched", args=["show", show.id]), {"watched_date": "2026-08-13"}
        )
        self.assertRedirects(response, show.get_absolute_url())
        self.assertTrue(TvWatch.objects.filter(user=self.user, show=show).exists())
        self.assertEqual(progress_state(self.user, show), "watched")

    @patch(
        "connectors.tmdb_connector.TMDbConnector.get_tv_season_details",
        side_effect=requests.ConnectionError,
    )
    def test_a_season_ticked_whose_episodes_cannot_be_read_is_taken_at_its_word(self, _read):
        show = TvShow.objects.create(tmdb_id=1397, title="Unread")
        TvSeason.objects.create(
            show=show, season_number=1, episode_count=3, air_date=datetime.date(2024, 4, 30)
        )
        response = self.client.post(
            reverse("tv_mark_watched", args=["show", show.id]),
            {"watched_date": "2026-08-13", "season": ["1"]},
        )
        self.assertRedirects(response, show.get_absolute_url())
        self.assertEqual(progress_state(self.user, show), "watched")

    def test_a_season_with_nothing_out_yet_can_still_be_regraded(self):
        later = TvSeason.objects.create(show=self.show, season_number=2, episode_count=1)
        TvEpisode.objects.create(
            season=later, episode_number=1, air_date=timezone.localdate() + datetime.timedelta(30)
        )
        set_watched(self.user, later, rating=2.0)
        response = self.client.post(
            reverse("tv_mark_watched", args=["season", later.id]),
            {"watched_date": "2026-08-13", "rating": "3.0"},
        )
        self.assertRedirects(response, later.get_absolute_url())
        self.assertEqual(TvWatch.objects.get(user=self.user, season=later).rating, 3.0)

    @patch(
        "connectors.tmdb_connector.TMDbConnector.get_tv_season_details",
        side_effect=requests.ConnectionError,
    )
    @patch(
        "connectors.tmdb_connector.TMDbConnector.get_tv_details",
        side_effect=requests.ConnectionError,
    )
    def test_a_season_seen_in_full_stays_seen_when_its_date_moves_later(self, *_reads):
        show = TvShow.objects.create(tmdb_id=1398, title="Moved")
        out = datetime.date(2024, 4, 30)
        season = TvSeason.objects.create(show=show, season_number=1, episode_count=1, air_date=out)
        episode = TvEpisode.objects.create(season=season, episode_number=1, air_date=out)
        set_watched(self.user, season, episodes_watched=[episode])
        later = timezone.localdate() + datetime.timedelta(days=30)
        TvSeason.objects.filter(pk=season.pk).update(air_date=later)
        TvEpisode.objects.filter(pk=episode.pk).update(air_date=later)
        url = reverse("tv_mark_watched", args=["show", show.id])

        page = self.client.get(url)
        sent = [row["value"] for row in page.context["children"] if row["checked"] and row["aired"]]
        self.client.post(url, {"watched_date": "2026-08-13", "season": sent})

        self.assertTrue(TvWatch.objects.filter(user=self.user, episode=episode).exists())

    def test_unmarking_removes_the_viewing_and_its_ticks(self):
        self._mark_season([self.e1, self.e2])
        response = self.client.post(reverse("tv_unmark_watched", args=["season", self.season.id]))
        self.assertRedirects(response, self.season.get_absolute_url())
        self.assertFalse(TvWatch.objects.filter(user=self.user).exists())
        self.assertIsNone(progress_state(self.user, self.season))

    def test_unmarking_a_single_episode_leaves_the_others(self):
        self._mark_season([self.e1, self.e2])
        self.client.post(reverse("tv_unmark_watched", args=["episode", self.e1.id]))
        self.assertFalse(TvWatch.objects.filter(user=self.user, episode=self.e1).exists())
        self.assertTrue(TvWatch.objects.filter(user=self.user, episode=self.e2).exists())

    def test_the_fallback_page_renders_the_picker(self):
        response = self.client.get(reverse("tv_mark_watched", args=["season", self.season.id]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'type="checkbox"')
        self.assertContains(response, 'name="episode"')

    def test_marking_requires_login(self):
        self.client.logout()
        response = self.client.post(
            reverse("tv_mark_watched", args=["season", self.season.id]),
            {"watched_date": "2026-08-13", "episode": [self.e1.id]},
        )
        self.assertEqual(response.status_code, 302)
        self.assertFalse(TvWatch.objects.filter(user=self.user).exists())


class DetailPageControlsTests(TestCase):
    """The detail pages carry the watched dialog and its picker for a member."""

    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("alice", password="pwd")
        cls.show = TvShow.objects.create(tmdb_id=1396, title="Breaking Bad")
        cls.season = TvSeason.objects.create(show=cls.show, season_number=1, episode_count=1)
        TvEpisode.objects.create(season=cls.season, episode_number=1)

    def setUp(self):
        self.client.force_login(self.user)

    def test_show_page_offers_the_dialog_and_lists_its_seasons(self):
        response = self.client.get(self.show.get_absolute_url())
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="tv-mark-dialog"')
        self.assertContains(response, 'name="season"')
        log_url = reverse("tv_mark_watched", args=["show", self.show.id])
        self.assertInHTML(
            f'<a href="{log_url}" data-bs-toggle="modal" data-bs-target="#tv-mark-dialog"'
            ' class="own-rating own-rating--none">'
            '<span class="visually-hidden">Your rating</span>Not rated</a>',
            response.content.decode(),
        )
        # A multi-line {# #} would leak as text; template comments must not show.
        self.assertNotContains(response, "picker page")

    def test_season_page_lists_its_episodes_in_the_dialog(self):
        response = self.client.get(self.season.get_absolute_url())
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="tv-mark-dialog"')
        self.assertContains(response, 'name="episode"')

    def test_a_new_season_nudges_a_finished_show(self):
        # The whole show watched, then a season airs: the finished show surfaces
        # the gap instead of silently reading complete.
        episode = self.season.episodes.get()
        week = datetime.timedelta(days=7)
        set_watched(
            self.user,
            self.show,
            episodes_watched=[episode],
            watched_date=timezone.now() - week,
        )
        TvSeason.objects.create(
            show=self.show,
            season_number=2,
            episode_count=3,
            air_date=timezone.localdate() - datetime.timedelta(days=1),
        )
        response = self.client.get(self.show.get_absolute_url())
        self.assertContains(response, "3 new episodes")

    def test_a_fully_watched_season_reads_as_watched_and_offers_a_rewatch(self):
        episode = self.season.episodes.get()
        set_watched(self.user, self.show, episodes_watched=[episode])
        response = self.client.get(self.season.get_absolute_url())
        self.assertContains(response, "Remove from watched")
        self.assertContains(response, "Watch it again")
        self.assertNotContains(response, "Add to watchlist")

    def test_editing_an_episode_from_a_row_returns_a_dialog_fragment(self):
        episode = self.season.episodes.get()
        response = self.client.get(
            reverse("tv_mark_watched", args=["episode", episode.id]),
            HTTP_HX_REQUEST="true",
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "<form")
        # A fragment for the dialog, not the whole page wrapped around it.
        self.assertNotContains(response, "<html")
