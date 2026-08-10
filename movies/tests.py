from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from .models import Movie, Watched
from fedi.models import FediActivity
from fedi.utils_actor import ensure_activitypub_identity
import uuid


class MovieDetailsWatchedTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="user", password="pass")
        ensure_activitypub_identity(self.user, expose=True)
        self.actor = self.user.fediactor
        self.movie = Movie.objects.create(
            tmdb_id=1,
            title="Test Movie",
            overview="Overview",
            release_date="2020-01-01",
            tmdb_poster_path="/test.jpg",
            original_language="en",
            budget="0",
            runtime="0",
            tmdb_vote_average=1,
            tmdb_vote_count=1,
            imdb_id="tt123",
            last_updated=int(timezone.now().timestamp()),
        )
        self.client.login(username="user", password="pass")

    def test_add_watched_button_when_not_watched(self):
        url = reverse("movie_details", args=[self.movie.id])
        response = self.client.get(url)
        self.assertContains(response, "Add to Watched")

    def test_remove_watched_button_when_watched(self):
        Watched.objects.create(user=self.user, movie=self.movie, watched_date=timezone.now())
        url = reverse("movie_details", args=[self.movie.id])
        response = self.client.get(url)
        self.assertContains(response, "Remove from Watched")

    def test_user_activity_shows_reply_count(self):
        watched = Watched.objects.create(
            user=self.user,
            movie=self.movie,
            watched_date=timezone.now(),
            review="Nice",
        )
        note_id = f"https://example.com/notes/{uuid.uuid4()}"
        payload = {
            "@context": ["https://www.w3.org/ns/activitystreams"],
            "id": f"https://example.com/activity/{uuid.uuid4()}",
            "type": "Create",
            "actor": self.actor.actor_id,
            "object": {
                "id": note_id,
                "type": "Note",
                "content": "Nice",
                "url": f"https://example.com/movies/details/{self.movie.id}",
            },
        }
        act = FediActivity.objects.create(
            actor=self.actor, ap_id=payload["id"], type="Create", payload=payload
        )
        watched.activity = act
        watched.ap_object_id = note_id
        watched.save()
        url = reverse("movie_details", args=[self.movie.id])
        response = self.client.get(url)
        self.assertContains(response, "0 replies")


# Shaped like a real TMDB response: the date is a string and the average a float.
TMDB_PAYLOAD = {
    "title": "Ghost in the Shell",
    "overview": "In the year 2029, the barriers of our world have been broken down.",
    "release_date": "1995-11-18",
    "original_language": "ja",
    "budget": 10000000,
    "runtime": 83,
    "vote_average": 7.925,
    "vote_count": 4321,
    "imdb_id": "tt0113568",
    "poster_path": "/poster.jpg",
}


class MovieDetailsTmdbRefreshTests(TestCase):
    """A visit that refreshes TMDB data must render it with the model's types."""

    def setUp(self):
        # An empty overview marks the record as incomplete, which is what sends
        # the view down the TMDB refresh path.
        self.movie = Movie.objects.create(
            tmdb_id=9323,
            title="Ghost in the Shell",
            overview="",
            release_date="1995-11-18",
            tmdb_poster_path="",
        )

    @patch("movies.views.TMDbConnector")
    def test_release_year_is_rendered_on_the_refreshing_request(self, connector_cls):
        connector_cls.return_value.get_movie_details.return_value = TMDB_PAYLOAD

        response = self.client.get(reverse("movie_details", args=[self.movie.id]))

        self.assertContains(response, "(1995)")

    @patch("movies.views.TMDbConnector")
    def test_vote_average_keeps_its_precision_and_shows_one_decimal(self, connector_cls):
        connector_cls.return_value.get_movie_details.return_value = TMDB_PAYLOAD

        response = self.client.get(reverse("movie_details", args=[self.movie.id]))

        self.assertContains(response, "7.9/10")
        self.movie.refresh_from_db()
        self.assertEqual(self.movie.tmdb_vote_average, 7.925)

    @patch("movies.views.TMDbConnector")
    def test_unknown_release_date_renders_without_empty_parentheses(self, connector_cls):
        connector_cls.return_value.get_movie_details.return_value = {
            **TMDB_PAYLOAD,
            "title": "Unreleased",
            "release_date": "",
        }
        movie = Movie.objects.create(
            tmdb_id=1234,
            title="Unreleased",
            overview="",
            release_date=None,
            tmdb_poster_path="",
        )

        response = self.client.get(reverse("movie_details", args=[movie.id]))

        self.assertIsNone(Movie.objects.get(pk=movie.pk).release_date)
        self.assertContains(response, 'alt="Poster: Unreleased"')
        self.assertNotContains(response, "()</span>")

    @patch("movies.views.TMDbConnector")
    def test_complete_record_without_last_updated_still_renders(self, connector_cls):
        connector_cls.return_value.get_movie_details.return_value = TMDB_PAYLOAD
        # Every field is populated except the freshness stamp, so the staleness
        # comparison is the only thing left to decide whether to refresh.
        movie = Movie.objects.create(
            tmdb_id=9323,
            title="Ghost in the Shell",
            overview="Complete",
            release_date="1995-11-18",
            original_language="ja",
            budget="10000000",
            runtime="83",
            tmdb_vote_average=7.925,
            tmdb_vote_count=4321,
            imdb_id="tt0113568",
            tmdb_poster_path="/poster.jpg",
            last_updated=None,
        )

        response = self.client.get(reverse("movie_details", args=[movie.id]))

        self.assertEqual(response.status_code, 200)
