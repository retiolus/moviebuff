"""A page shows a title and its summary in the reader's language.

The language is the reader's — their setting, their cookie, their browser —
never one the server imposes: English stays what an English reader gets.
"""

import time
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone, translation

from moviebuff.shelves import movie_card
from movies.models import Movie
from tv.models import TvShow

FRESH = {
    "overview": "At a tiny Parisian café…",
    "release_date": "2001-04-25",
    "original_language": "fr",
    "budget": 1,
    "runtime": 122,
    "genres": ["Comedy"],
    "status": "Released",
    "tmdb_vote_average": 7.9,
    "tmdb_vote_count": 10,
    "imdb_id": "tt0211915",
    "tmdb_poster_path": "/amelie.jpg",
}

AMELIE_FR = {
    "fr": {
        "title": "Le Fabuleux Destin d'Amélie Poulain",
        "overview": "Amélie, une jeune serveuse dans un bar de Montmartre…",
    }
}


class FilmPageLanguageTests(TestCase):
    def setUp(self):
        # A request in French leaves French active in this thread; hand the
        # next test the language it expects.
        self.addCleanup(translation.activate, settings.LANGUAGE_CODE)
        self.movie = Movie.objects.create(
            tmdb_id=194,
            title="Amélie",
            original_title="Le Fabuleux Destin d'Amélie Poulain",
            translations=AMELIE_FR,
            last_updated=int(time.time()),
            **FRESH,
        )
        # A fresh row: the page must not go to TMDB to be drawn.
        patcher = patch("movies.services.TMDbConnector")
        self.connector = patcher.start()
        self.addCleanup(patcher.stop)

    def page(self, language):
        return self.client.get(
            reverse("movie_details", args=[self.movie.id]), HTTP_ACCEPT_LANGUAGE=language
        )

    def test_a_french_reader_reads_the_french_title_and_summary(self):
        response = self.page("fr")

        self.assertContains(response, "Le Fabuleux Destin d&#x27;Amélie Poulain")
        self.assertContains(response, "Amélie, une jeune serveuse")
        self.connector.assert_not_called()

    def test_an_english_reader_is_not_handed_french(self):
        response = self.page("en")

        self.assertContains(response, "At a tiny Parisian café")
        self.assertNotContains(response, "une jeune serveuse")

    def test_the_original_title_is_not_repeated_when_it_is_the_title_shown(self):
        response = self.page("fr")

        self.assertNotIn("original_title", [row["key"] for row in response.context["facts"]])
        english = self.page("en")
        self.assertIn("original_title", [row["key"] for row in english.context["facts"]])


class SeriesPageLanguageTests(TestCase):
    def setUp(self):
        # A request in French leaves French active in this thread; hand the
        # next test the language it expects.
        self.addCleanup(translation.activate, settings.LANGUAGE_CODE)
        self.show = TvShow.objects.create(
            tmdb_id=64439,
            title="The Bureau",
            original_title="Le Bureau des légendes",
            overview="Inside the DGSE…",
            translations={
                "fr": {"title": "Le Bureau des légendes", "overview": "Au cœur de la DGSE…"}
            },
        )
        TvShow.objects.filter(pk=self.show.pk).update(updated_at=timezone.now())
        patcher = patch("tv.services.TMDbConnector")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_french_reader_reads_the_french_title_and_summary(self):
        response = self.client.get(self.show.get_absolute_url(), HTTP_ACCEPT_LANGUAGE="fr")

        self.assertContains(response, "Au cœur de la DGSE")

    def test_an_english_reader_reads_the_english_one(self):
        response = self.client.get(self.show.get_absolute_url(), HTTP_ACCEPT_LANGUAGE="en")

        self.assertContains(response, "Inside the DGSE")


class ShelfLanguageTests(TestCase):
    def setUp(self):
        self.addCleanup(translation.activate, settings.LANGUAGE_CODE)

    def test_a_shelf_card_is_titled_in_the_reader_s_language(self):
        movie = Movie.objects.create(
            tmdb_id=194, title="Amélie", translations=AMELIE_FR, overview=""
        )

        with translation.override("fr"):
            self.assertEqual(movie_card(movie, None)["title"], AMELIE_FR["fr"]["title"])
        with translation.override("en"):
            self.assertEqual(movie_card(movie, None)["title"], "Amélie")

    def test_a_member_s_setting_decides_over_the_browser(self):
        user = get_user_model().objects.create_user("alice", password="pwd")
        profile = user.userprofile
        profile.language = "fr"
        profile.save()
        movie = Movie.objects.create(
            tmdb_id=194,
            title="Amélie",
            translations=AMELIE_FR,
            last_updated=int(time.time()),
            **FRESH,
        )
        self.client.force_login(user)
        with patch("movies.services.TMDbConnector"):
            response = self.client.get(
                reverse("movie_details", args=[movie.id]), HTTP_ACCEPT_LANGUAGE="en"
            )

        self.assertContains(response, "une jeune serveuse")
