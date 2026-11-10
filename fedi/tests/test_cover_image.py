"""The poster, named twice, because two kinds of reader look in two places.

An ActivityStreams reader wants an ``Image`` object under ``image``; a
catalogue importing the work reads a bare address off ``cover_image_url``, and a
film or a show that arrives without its poster is one nobody recognises on a
shelf. Neither spelling is private to this server, so both are served.
"""

from django.test import TestCase, override_settings

from fedi.services.movies import movie_ap_object
from fedi.services.tv import tv_ap_object
from movies.models import Movie
from tv.models import TvSeason, TvShow


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class MoviePosterTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.movie = Movie.objects.create(
            tmdb_id=98, title="Gladiator", overview="", tmdb_poster_path="/poster.jpg"
        )

    def test_the_poster_is_served_under_both_names(self):
        obj = movie_ap_object(self.movie)

        self.assertEqual(obj["cover_image_url"], self.movie.poster_url_large)
        self.assertEqual(obj["image"], {"type": "Image", "url": self.movie.poster_url_large})

    def test_the_term_is_declared_beside_the_others(self):
        vocabulary = movie_ap_object(self.movie)["@context"][1]

        self.assertEqual(vocabulary["cover_image_url"], "moviebuff:cover_image_url")

    def test_a_film_with_no_poster_claims_none(self):
        self.movie.tmdb_poster_path = ""

        self.assertNotIn("cover_image_url", movie_ap_object(self.movie))


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class ShowPosterTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.show = TvShow.objects.create(
            tmdb_id=1396, title="Breaking Bad", tmdb_poster_path="/bb.jpg"
        )
        cls.season = TvSeason.objects.create(show=cls.show, season_number=1)

    def test_the_poster_is_served_under_both_names(self):
        obj = tv_ap_object(self.show, "show")

        self.assertEqual(obj["cover_image_url"], self.show.poster_url_card)
        self.assertEqual(obj["image"], {"type": "Image", "url": self.show.poster_url_card})

    def test_a_season_wears_the_poster_of_the_show_it_sits_under(self):
        obj = tv_ap_object(self.season, "season")

        self.assertEqual(obj["cover_image_url"], self.show.poster_url_card)

    def test_the_term_is_declared_beside_the_others(self):
        vocabulary = tv_ap_object(self.show, "show")["@context"][1]

        self.assertEqual(vocabulary["cover_image_url"], "moviebuff:cover_image_url")

    def test_a_show_with_no_poster_claims_none(self):
        self.show.tmdb_poster_path = ""

        self.assertNotIn("cover_image_url", tv_ap_object(self.show, "show"))
