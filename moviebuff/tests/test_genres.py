"""What a title's genres are, where they come from, and filling in the old ones."""

import time
from io import StringIO
from unittest.mock import Mock, patch

import requests
from django.core.management import call_command
from django.test import TestCase

from movies.models import Movie
from movies.services import refresh_movie
from tv.models import TvShow
from tv.services.catalogue import ensure_show

MOVIE_PAYLOAD = {
    "title": "Zodiac",
    "overview": "A cartoonist becomes obsessed.",
    "release_date": "2007-03-02",
    "genres": [{"id": 80, "name": "Crime"}, {"id": 18, "name": "Drama"}],
    "poster_path": "/z.jpg",
}

SHOW_PAYLOAD = {
    "name": "Severance",
    "first_air_date": "2022-02-18",
    "genres": [{"id": 9648, "name": "Mystery"}, {"id": 18, "name": "Drama"}],
    "poster_path": "/s.jpg",
    "seasons": [],
}


class CapturedFromTmdbTests(TestCase):
    def test_a_film_keeps_the_genres_its_payload_names(self):
        movie = Movie.objects.create(tmdb_id=1949, title="", overview="", tmdb_poster_path="")
        connector = Mock()
        connector.get_movie_details.return_value = MOVIE_PAYLOAD

        refresh_movie(movie, connector=connector)

        self.assertEqual(Movie.objects.get(pk=movie.pk).genres, ["Crime", "Drama"])

    def test_a_film_catalogued_without_genres_is_read_again_for_them(self):
        movie = Movie.objects.create(
            tmdb_id=1949,
            title="Zodiac",
            overview="x",
            tmdb_poster_path="/z.jpg",
            release_date="2007-03-02",
            original_language="en",
            budget="1",
            runtime="157",
            status="Released",
            tmdb_vote_average=7.7,
            tmdb_vote_count=10,
            imdb_id="tt0443706",
            last_updated=int(time.time()),
        )
        connector = Mock()
        connector.get_movie_details.return_value = MOVIE_PAYLOAD

        refresh_movie(movie, connector=connector)

        connector.get_movie_details.assert_called_once()

    def test_a_series_keeps_the_genres_its_payload_names(self):
        connector = Mock()
        connector.get_tv_details.return_value = SHOW_PAYLOAD

        show = ensure_show(95396, connector=connector)

        self.assertEqual(show.genres, ["Mystery", "Drama"])


class BackfillTests(TestCase):
    def run_command(self, connector, **opts):
        with patch(
            "moviebuff.management.commands.backfill_genres.TMDbConnector",
            return_value=connector,
        ):
            call_command("backfill_genres", stdout=StringIO(), stderr=StringIO(), **opts)

    def a_connector(self):
        connector = Mock()
        connector.get_movie_details.return_value = MOVIE_PAYLOAD
        connector.get_tv_details.return_value = SHOW_PAYLOAD
        return connector

    def test_a_film_and_a_series_catalogued_without_genres_are_filled_in(self):
        movie = Movie.objects.create(tmdb_id=1, title="Old", overview="", tmdb_poster_path="")
        show = TvShow.objects.create(tmdb_id=2, title="Older", tmdb_poster_path="")

        self.run_command(self.a_connector())

        self.assertEqual(Movie.objects.get(pk=movie.pk).genres, ["Crime", "Drama"])
        self.assertEqual(TvShow.objects.get(pk=show.pk).genres, ["Mystery", "Drama"])

    def test_a_title_that_already_has_its_genres_is_not_asked_about_again(self):
        Movie.objects.create(
            tmdb_id=1, title="Known", overview="", tmdb_poster_path="", genres=["Crime"]
        )
        connector = self.a_connector()

        self.run_command(connector)

        connector.get_movie_details.assert_not_called()

    def test_a_title_tmdb_will_not_answer_for_is_left_for_the_next_run(self):
        movie = Movie.objects.create(tmdb_id=1, title="Gone", overview="", tmdb_poster_path="")
        connector = self.a_connector()
        connector.get_movie_details.side_effect = requests.RequestException("down")

        self.run_command(connector)

        self.assertEqual(Movie.objects.get(pk=movie.pk).genres, [])

    def test_a_limit_stops_the_walk_where_it_says(self):
        for tmdb_id in range(1, 4):
            Movie.objects.create(
                tmdb_id=tmdb_id, title=f"Film {tmdb_id}", overview="", tmdb_poster_path=""
            )
        connector = self.a_connector()

        self.run_command(connector, limit=2)

        self.assertEqual(Movie.objects.exclude(genres=[]).count(), 2)
