"""A peer's review stays folded under the warning its author put over it.

On a title's page as in the feeds: the page lists the rows the reviews were
filed in, so each row keeps the note's ``summary``.
"""

from django.contrib.auth import get_user_model
from django.test import TestCase

from fedi.models import FediRemoteActor, FediRemoteReview
from fedi.services.movies import upsert_remote_review
from fedi.services.tv import upsert_remote_tv_review
from movies.tests.test_logging import complete_movie
from tv.models import FediRemoteTvReview, TvEpisode, TvSeason, TvShow

PUBLIC = "https://www.w3.org/ns/activitystreams#Public"
BOB = "https://peer.example/users/bob"
FOLDED = '<details class="activity-spoiler mb-1">'


class PeerReviewWarningTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.peer = FediRemoteActor.objects.create(
            id=BOB, username="bob", host="peer.example", is_moviebuff=True
        )
        cls.movie = complete_movie()
        cls.show = TvShow.objects.create(tmdb_id=1396, title="Breaking Bad")
        season = TvSeason.objects.create(show=cls.show, season_number=1, episode_count=9)
        cls.episode = TvEpisode.objects.create(season=season, episode_number=9)
        cls.reader = get_user_model().objects.create_user("alice", password="pwd")

    def setUp(self):
        self.client.force_login(self.reader)

    def film_review(self, **over):
        note = {
            "id": f"{BOB}/notes/film",
            "type": "Note",
            "movie": {"tmdb_id": self.movie.tmdb_id},
            "review": "Tyler is him.",
            "to": [PUBLIC],
            **over,
        }
        return upsert_remote_review(self.peer, note, allow_fetch=False)

    def series_review(self, **over):
        note = {
            "id": f"{BOB}/notes/series",
            "type": "Note",
            "tv": {"type": "episode", "tmdb_id": 1396, "season_number": 1, "episode_number": 9},
            "watchState": "complete",
            "review": "Walt!",
            "to": [PUBLIC],
            **over,
        }
        return upsert_remote_tv_review(self.peer, note, allow_fetch=False)

    def assert_folded(self, page, words, warning):
        body = page.content.decode()
        folded = body.index(FOLDED)
        self.assertIn(warning, body[folded:])
        self.assertLess(body.index(words, folded), body.index("</details>", folded))

    def test_a_peer_s_film_review_keeps_its_warning(self):
        self.film_review(summary="Spoiler: <b>Fight Club</b> (1999)")

        self.assertEqual(FediRemoteReview.objects.get().warning, "Spoiler: Fight Club (1999)")

    def test_a_peer_s_series_review_keeps_its_warning(self):
        self.series_review(summary="Spoiler: Breaking Bad S01E09")

        self.assertEqual(FediRemoteTvReview.objects.get().warning, "Spoiler: Breaking Bad S01E09")

    def test_an_edit_that_lifts_the_warning_lifts_it_here(self):
        self.film_review(summary="Spoiler: Fight Club (1999)")
        self.series_review(summary="Spoiler: Breaking Bad S01E09")

        self.film_review()
        self.series_review()

        self.assertEqual(FediRemoteReview.objects.get().warning, "")
        self.assertEqual(FediRemoteTvReview.objects.get().warning, "")

    def test_the_film_page_folds_it_under_its_warning(self):
        self.film_review(summary="Spoiler: Fight Club (1999)")

        page = self.client.get(self.movie.get_absolute_url())

        self.assert_folded(page, "Tyler is him.", "Spoiler: Fight Club (1999)")

    def test_the_film_page_draws_a_review_without_one_open(self):
        self.film_review()

        page = self.client.get(self.movie.get_absolute_url())

        self.assertContains(page, "Tyler is him.")
        self.assertNotContains(page, "activity-spoiler")

    def test_the_episode_page_folds_it_under_its_warning(self):
        self.series_review(summary="Spoiler: Breaking Bad S01E09")

        page = self.client.get(self.episode.get_absolute_url())

        self.assert_folded(page, "Walt!", "Spoiler: Breaking Bad S01E09")

    def test_the_episode_page_draws_a_review_without_one_open(self):
        self.series_review()

        page = self.client.get(self.episode.get_absolute_url())

        self.assertContains(page, "Walt!")
        self.assertNotContains(page, "activity-spoiler")
