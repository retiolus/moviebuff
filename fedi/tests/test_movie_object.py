from datetime import UTC, datetime
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from fedi.models import FediActivity
from fedi.services.movies import movie_ap_object
from moviebuff.catalogues import SOURCE_WIKIDATA
from movies.models import Movie, MovieAlias
from movies.tests.factories import logged

PEER_MOVIE = "https://peer.example/movies/details/4/"


def catalogue_object(**overrides):
    """Return the movie object a peer serves at its own movie address."""
    data = {
        "id": PEER_MOVIE,
        "type": "Movie",
        "url": PEER_MOVIE,
        "name": "Gladiator",
        "imdb": "tt0172495",
        "tmdb_id": 98,
        "external_resources": [
            {"url": "https://www.themoviedb.org/movie/98"},
            {"url": "https://www.imdb.com/title/tt0172495/"},
        ],
    }
    data.update(overrides)
    return data


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class MovieApObjectTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.movie = Movie.objects.create(
            tmdb_id=98,
            imdb_id="tt0172495",
            title="Gladiator",
            overview="A general turned gladiator.",
            release_date="2000-05-01",
            tmdb_poster_path="/poster.jpg",
        )

    def test_the_object_speaks_for_the_address_it_is_served_at(self):
        obj = movie_ap_object(self.movie)
        expected = f"https://example.com/movies/details/{self.movie.id}/"

        self.assertEqual(obj["id"], expected)
        self.assertEqual(obj["url"], expected)
        self.assertEqual(obj["type"], "Movie")

    def test_the_object_says_it_is_a_film_in_a_catalogues_own_words(self):
        # NeoDB refuses a document without ``category`` as no catalogue item at all.
        self.assertEqual(movie_ap_object(self.movie)["category"], "movie")

    def test_the_object_carries_the_identifiers_a_peer_matches_on(self):
        obj = movie_ap_object(self.movie)

        self.assertEqual(obj["imdb"], "tt0172495")
        self.assertEqual(obj["tmdb_id"], 98)
        self.assertEqual(obj["release_date"], "2000-05-01")
        urls = [resource["url"] for resource in obj["external_resources"]]
        self.assertIn("https://www.themoviedb.org/movie/98", urls)
        self.assertIn("https://www.imdb.com/title/tt0172495/", urls)

    def test_the_object_publishes_what_wikidata_gave_and_only_what_has_an_address(self):
        for provider, value in (
            ("wikidata", "Q128518"),
            ("letterboxd", "gladiator-2000"),
            ("douban", "1293530"),
            ("P2603", "4537"),
        ):
            self.movie.external_ids.create(provider=provider, value=value, source=SOURCE_WIKIDATA)

        urls = [r["url"] for r in movie_ap_object(self.movie)["external_resources"]]

        self.assertIn("https://www.wikidata.org/wiki/Q128518", urls)
        self.assertIn("https://letterboxd.com/film/gladiator-2000/", urls)
        self.assertIn("https://movie.douban.com/subject/1293530/", urls)
        self.assertFalse([url for url in urls if "4537" in url])

    def test_the_object_republishes_the_addresses_it_has_been_paired_with(self):
        MovieAlias.objects.create(movie=self.movie, url=PEER_MOVIE)

        urls = [r["url"] for r in movie_ap_object(self.movie)["external_resources"]]

        self.assertIn(PEER_MOVIE, urls)


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class MovieAddressNegotiationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.movie = Movie.objects.create(
            tmdb_id=98, title="Gladiator", overview="", tmdb_poster_path=""
        )

    def test_a_peer_asking_for_activitystreams_gets_the_movie(self):
        response = self.client.get(
            reverse("movie_details", args=[self.movie.id]),
            headers={"accept": "application/activity+json"},
        )

        self.assertEqual(response["Content-Type"], "application/activity+json")
        # Locale negotiation adds its own entry; only ours has to be there.
        self.assertIn("Accept", response["Vary"].split(", "))
        self.assertEqual(response.json()["type"], "Movie")

    def test_a_browser_still_gets_the_page(self):
        with patch("movies.services.TMDbConnector") as connector:
            connector.return_value.get_movie_details.return_value = {}
            response = self.client.get(reverse("movie_details", args=[self.movie.id]))

        self.assertEqual(response.status_code, 200)
        self.assertIn("text/html", response["Content-Type"])


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class NoteReferencesTheMovieTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.user = User.objects.create_user(username="alice", password="pwd")
        profile = cls.user.userprofile
        profile.fedi_enabled = True
        profile.save()
        cls.movie = Movie.objects.create(
            tmdb_id=98,
            imdb_id="tt0172495",
            title="Gladiator",
            overview="",
            release_date="2000-05-01",
            tmdb_poster_path="",
        )

    @override_settings(TIME_ZONE="Europe/Paris")
    def test_a_viewing_points_at_the_movie_and_says_when(self):
        # Half past midnight in Paris, still the day before in UTC.
        logged(
            user=self.user,
            movie=self.movie,
            watched_date=datetime(2026, 10, 3, 22, 30, tzinfo=UTC),
        )

        obj = FediActivity.objects.order_by("-id").first().payload["object"]

        # The film first, and the words the sentence ends on after it: a
        # catalogue reads the one entry it knows and steps over the rest.
        self.assertEqual(
            obj["tag"][0],
            {
                "type": "Movie",
                "href": f"https://example.com/movies/details/{self.movie.id}/",
                "name": "Gladiator (2000)",
            },
        )
        self.assertEqual({tag["type"] for tag in obj["tag"][1:]}, {"Hashtag"})
        self.assertEqual(obj["startTime"], "2026-10-04T00:30:00+02:00")
