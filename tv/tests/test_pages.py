"""The catalogue pages render, and search reaches TMDB without hitting it in a test."""

from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from tv.models import TvEpisode, TvSeason, TvShow, TvWatch


class CataloguePageTests(TestCase):
    def setUp(self):
        self.show = TvShow.objects.create(
            tmdb_id=1399, title="Game of Thrones", overview="Nine noble families."
        )
        self.season = TvSeason.objects.create(show=self.show, season_number=1, name="Season 1")
        self.episode = TvEpisode.objects.create(
            season=self.season, episode_number=1, name="Winter Is Coming", tmdb_episode_id=63056
        )

    def test_the_old_landing_forwards_off_the_retired_tv_section(self):
        # There is no TV landing any more; /tv/ forwards to the member's own page.
        self.assertEqual(self.client.get(reverse("tv_home")).status_code, 302)

    def test_the_show_page_lists_its_seasons(self):
        response = self.client.get(self.show.get_absolute_url())
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Game of Thrones")
        self.assertContains(response, "Season 1")

    def test_the_season_page_lists_its_episodes(self):
        response = self.client.get(self.season.get_absolute_url())
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Winter Is Coming")

    def test_the_episode_page_renders(self):
        response = self.client.get(self.episode.get_absolute_url())
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Winter Is Coming")


class SubjectReviewTests(TestCase):
    """Who wrote what about a subject, and what the reader may do with their own.

    It used to be two lists: "Your viewings" above the reviews, holding the
    reader's own review filed as a viewing, repeating the day and the grade the
    card beside it already gave.
    """

    def setUp(self):
        self.show = TvShow.objects.create(tmdb_id=1399, title="Game of Thrones")
        self.season = TvSeason.objects.create(show=self.show, season_number=1)
        self.episode = TvEpisode.objects.create(
            season=self.season, episode_number=1, name="Winter Is Coming"
        )
        self.user = User.objects.create_user("viewer", password="pass-for-tests")
        self.other = User.objects.create_user("stranger", password="pass-for-tests")

    def watch(self, user, subject_field, subject, **kwargs):
        return TvWatch.objects.create(
            user=user, watched_date=timezone.now(), **{subject_field: subject}, **kwargs
        )

    def test_the_readers_own_review_leads_the_reviews(self):
        self.watch(self.other, "show", self.show, review="Theirs.")
        self.watch(self.user, "show", self.show, review="Mine.")
        self.client.force_login(self.user)
        body = self.client.get(self.show.get_absolute_url()).content.decode()
        self.assertNotIn("tv-diary-title", body)
        reviews = body[body.index("tv-reviews-title") :]
        self.assertLess(reviews.index("Mine."), reviews.index("Theirs."))

    def test_a_viewing_the_reader_wrote_nothing_about_is_not_a_review(self):
        self.watch(self.user, "episode", self.episode, rating=4.0)
        self.client.force_login(self.user)
        response = self.client.get(self.episode.get_absolute_url())
        self.assertContains(response, "No one has reviewed this episode yet.")

    def test_the_readers_own_review_carries_what_can_be_done_with_it(self):
        mine = self.watch(self.user, "season", self.season, review="Mine.")
        self.client.force_login(self.user)
        response = self.client.get(self.season.get_absolute_url())
        self.assertContains(response, reverse("tv_edit_watch", args=[mine.id]))
        self.assertContains(response, reverse("tv_delete_watch", args=[mine.id]))

    def test_nobody_elses_review_offers_the_controls_for_it(self):
        theirs = self.watch(self.other, "season", self.season, review="Theirs.")
        self.client.force_login(self.user)
        response = self.client.get(self.season.get_absolute_url())
        self.assertContains(response, "Theirs.")
        self.assertNotContains(response, reverse("tv_edit_watch", args=[theirs.id]))
        self.assertNotContains(response, reverse("tv_delete_watch", args=[theirs.id]))

    def test_a_review_carries_the_band_a_post_carries(self):
        # A review is a post, and the row draws what a card draws under one: a
        # like, an answer, a boost, and the day it was watched as the way in.
        mine = self.watch(self.user, "show", self.show, review="Mine.")
        mine.refresh_from_db()
        self.assertTrue(mine.ap_object_id)
        self.client.force_login(self.user)
        response = self.client.get(self.show.get_absolute_url())
        self.assertContains(response, 'class="activity-action activity-like')
        self.assertContains(response, 'class="activity-action activity-boost')
        self.assertContains(response, "0 replies")
        self.assertContains(response, f'href="{mine.ap_object_id}"')

    def test_a_visitor_reads_the_reviews_and_is_offered_nothing_to_do_with_them(self):
        theirs = self.watch(self.other, "show", self.show, review="Theirs.")
        response = self.client.get(self.show.get_absolute_url())
        self.assertContains(response, "Theirs.")
        self.assertNotContains(response, reverse("tv_delete_watch", args=[theirs.id]))


class LegacySearchTests(TestCase):
    """Finding a show is the one catalogue search now; the show-only address forwards there."""

    def test_the_show_only_address_forwards_to_the_unified_search(self):
        response = self.client.get(reverse("tv_search"), {"q": "thrones"})
        self.assertRedirects(
            response,
            f"{reverse('search')}?q=thrones",
            fetch_redirect_response=False,
        )


class TmdbRedirectTests(TestCase):
    @patch("tv.services.TMDbConnector")
    def test_a_tmdb_id_ingests_the_show_and_lands_on_its_page(self, connector_cls):
        connector_cls.return_value.get_tv_details.return_value = {
            "id": 555,
            "name": "New Show",
            "seasons": [],
            "external_ids": {},
        }
        response = self.client.get(reverse("tv_tmdb_redirect", args=[555]))
        show = TvShow.objects.get(tmdb_id=555)
        self.assertRedirects(response, show.get_absolute_url())
