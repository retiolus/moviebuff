"""Three readings of one grade: this server, other servers, both at once.

A title used to carry two figures stacked one above the other, and a reader
could compare neither them nor tell what the title stood at overall. The card
now says all three on one line, and the third has to be the honest one — every
grader counted once, wherever they are.
"""

import time
from datetime import UTC, datetime

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from fedi.models import FediRemoteActor, FediRemoteReview
from moviebuff.rating_scopes import rating_scopes
from movies.models import Movie, Watched
from tv.models import TvShow, TvWatch

WHEN = datetime(2026, 9, 3, 20, 0, tzinfo=UTC)


def _by_scope(scopes):
    return {scope["scope"]: scope for scope in scopes}


class RatingScopesTests(SimpleTestCase):
    def test_the_three_are_named_and_ordered_left_to_right(self):
        scopes = rating_scopes((4.0, 2), (5.0, 1))

        self.assertEqual([scope["scope"] for scope in scopes], ["here", "elsewhere", "everywhere"])

    def test_each_side_keeps_its_own_figure(self):
        here, elsewhere, _ = rating_scopes((4.0, 2), (5.0, 1))

        self.assertEqual((here["average"], here["graders"]), (4.0, 2))
        self.assertEqual((elsewhere["average"], elsewhere["graders"]), (5.0, 1))

    def test_everywhere_weighs_each_side_by_the_people_behind_it(self):
        # Not the mean of the two means, which would be 3.0 and would let one
        # grader on a quiet peer outweigh the forty members who disagree.
        _, _, everywhere = rating_scopes((1.0, 40), (5.0, 1))

        self.assertAlmostEqual(everywhere["average"], 1.0975609756)
        self.assertEqual(everywhere["graders"], 41)

    def test_a_side_nobody_graded_carries_no_figure_and_no_weight(self):
        here, elsewhere, everywhere = rating_scopes((None, 0), (5.0, 1))

        self.assertIsNone(here["average"])
        self.assertEqual(here["graders"], 0)
        self.assertEqual(elsewhere["average"], 5.0)
        self.assertEqual((everywhere["average"], everywhere["graders"]), (5.0, 1))

    def test_nobody_anywhere_leaves_nothing_to_compare(self):
        self.assertEqual(rating_scopes((None, 0), (None, 0)), [])


@override_settings(ROOT_URLCONF="moviebuff.urls")
class RatingScopesOnAFilmTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.movie = Movie.objects.create(
            tmdb_id=98,
            title="Gladiator",
            # Anything missing sends the page to TMDB, and tests do no network.
            last_updated=int(time.time()),
        )
        cls.alice = get_user_model().objects.create_user(username="alice", password="pwd")
        cls.actor = FediRemoteActor.objects.create(
            id="https://peer.example/users/bob", username="bob", host="peer.example"
        )

    def test_the_page_carries_the_three_figures(self):
        Watched.objects.create(user=self.alice, movie=self.movie, rating=3.0, watched_date=WHEN)
        FediRemoteReview.objects.create(
            audience="public",
            ap_id="https://peer.example/notes/1",
            remote_actor=self.actor,
            movie=self.movie,
            rating=5.0,
        )

        response = self.client.get(reverse("movie_details", args=[self.movie.id]))

        scopes = _by_scope(response.context["rating_scopes"])
        self.assertEqual(scopes["here"]["average"], 3.0)
        self.assertEqual(scopes["elsewhere"]["average"], 5.0)
        self.assertEqual(scopes["everywhere"]["average"], 4.0)
        self.assertContains(response, "This server")
        self.assertContains(response, "Other servers")
        self.assertContains(response, "Every server")

    def test_a_film_nobody_graded_says_so_in_a_sentence(self):
        response = self.client.get(reverse("movie_details", args=[self.movie.id]))

        self.assertEqual(response.context["rating_scopes"], [])
        self.assertContains(response, "Nobody has rated this yet.")


@override_settings(ROOT_URLCONF="moviebuff.urls")
class RatingScopesOnASeriesTests(TestCase):
    """The same line, drawn from the fold a series grades are read through."""

    @classmethod
    def setUpTestData(cls):
        cls.show = TvShow.objects.create(tmdb_id=95396, title="Severance")
        cls.alice = get_user_model().objects.create_user(username="alice", password="pwd")

    def test_the_show_page_carries_the_three_figures(self):
        TvWatch.objects.create(user=self.alice, show=self.show, rating=4.0, watched_date=WHEN)

        response = self.client.get(reverse("tv_show", args=[self.show.id]))

        scopes = _by_scope(response.context["rating_scopes"])
        self.assertEqual(scopes["here"]["average"], 4.0)
        self.assertIsNone(scopes["elsewhere"]["average"])
        everywhere = scopes["everywhere"]
        self.assertEqual((everywhere["average"], everywhere["graders"]), (4.0, 1))
