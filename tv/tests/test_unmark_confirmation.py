"""An unmark that would destroy something the member wrote asks first.

A bare tick is a fact and comes off in one press. A viewing carrying a grade or a
review is a deliberate entry, and the sweep takes the words and the note that
published them along with it — so that case is asked about, on a page, which is
also the only way of asking that survives scripting being off.
"""

from datetime import timedelta

from django.contrib.auth import get_user_model
from django.contrib.messages import get_messages
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from moviebuff.shelf_rows import CORRECTION_WINDOW
from tv.models import TvEpisode, TvSeason, TvShow, TvWatch
from tv.services.viewings import quick_watch


class UnmarkConfirmationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("alice", password="pwd")
        cls.show = TvShow.objects.create(tmdb_id=1, title="The Leftovers")
        cls.season = TvSeason.objects.create(show=cls.show, season_number=1, episode_count=2)
        cls.episode = TvEpisode.objects.create(season=cls.season, episode_number=1)
        TvEpisode.objects.create(season=cls.season, episode_number=2)
        cls.url = reverse("tv_unmark_watched", args=["episode", cls.episode.id])

    def setUp(self):
        self.client.force_login(self.user)

    def _grade(self, **fields):
        quick_watch(self.user, self.episode)
        TvWatch.objects.filter(user=self.user, episode=self.episode).update(**fields)

    def test_a_bare_tick_still_comes_off_in_one_press(self):
        quick_watch(self.user, self.episode)
        self.client.post(self.url)
        self.assertFalse(TvWatch.objects.filter(user=self.user, episode=self.episode).exists())

    def said_after_posting(self):
        response = self.client.post(self.url)
        return [str(message) for message in get_messages(response.wsgi_request)]

    def test_a_slip_promises_nothing_about_a_post_it_took_down(self):
        quick_watch(self.user, self.episode)
        self.assertEqual(self.said_after_posting(), ["Taken off."])

    def test_an_old_viewing_with_a_post_says_the_post_stays(self):
        self._grade(
            rating=4.5,
            ap_object_id="https://example.com/notes/1",
            created_at=timezone.now() - CORRECTION_WINDOW - timedelta(days=1),
        )
        self.assertEqual(
            self.said_after_posting(), ["Taken off. Your post stays where it was published."]
        )

    def test_a_graded_viewing_is_shown_before_it_is_destroyed(self):
        self._grade(rating=4.5)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "tv/unmark_confirm.html")
        # Asking is not doing: nothing is gone until the form comes back.
        self.assertTrue(TvWatch.objects.filter(user=self.user, episode=self.episode).exists())

    def test_the_words_at_stake_are_quoted_back(self):
        self._grade(review="the finest hour of television ever made")
        response = self.client.get(self.url)
        self.assertContains(response, "the finest hour of television ever made")

    def test_confirming_carries_it_out(self):
        self._grade(rating=4.5)
        self.client.post(self.url)
        self.assertFalse(TvWatch.objects.filter(user=self.user, episode=self.episode).exists())

    def test_nothing_deliberate_means_no_page_to_show(self):
        # A GET is how the page is reached; with nothing to lose there is nothing
        # to ask about, and offering an empty confirmation would be its own bug.
        quick_watch(self.user, self.episode)
        self.assertEqual(self.client.get(self.url).status_code, 404)

    def test_a_season_asks_about_its_own_viewing_not_its_episodes(self):
        # Unmarking a season spares the graded episodes underneath it, so those
        # are not what the member is being warned they will lose.
        self._grade(rating=5.0)
        season_url = reverse("tv_unmark_watched", args=["season", self.season.id])
        self.assertEqual(self.client.get(season_url).status_code, 404)
