import socket
from unittest.mock import patch

from django.test import TestCase, override_settings

from fedi.services.movies import ensure_movie_from_note
from fedi.utils import is_public_https_url
from movies.models import Movie, MovieAlias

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
class MovieReferenceResolutionTests(TestCase):
    def setUp(self):
        self.movie = Movie.objects.create(
            tmdb_id=98,
            imdb_id="tt0172495",
            title="Gladiator",
            overview="A general turned gladiator.",
            release_date="2000-05-01",
            tmdb_poster_path="/poster.jpg",
        )

    def note(self, href=PEER_MOVIE):
        return {
            "id": "https://peer.example/notes/1",
            "type": "Note",
            "tag": [{"type": "Movie", "href": href, "name": "Gladiator (2000)"}],
        }

    def test_a_reference_to_our_own_page_needs_no_network(self):
        here = f"https://example.com/movies/details/{self.movie.id}/"

        with patch("fedi.services.movies.fetch_ap_object") as fetch:
            movie = ensure_movie_from_note(self.note(here), allow_fetch=True)

        self.assertEqual(movie, self.movie)
        fetch.assert_not_called()

    def test_an_address_already_paired_needs_no_network(self):
        MovieAlias.objects.create(movie=self.movie, url=PEER_MOVIE)

        with patch("fedi.services.movies.fetch_ap_object") as fetch:
            movie = ensure_movie_from_note(self.note(), allow_fetch=True)

        self.assertEqual(movie, self.movie)
        fetch.assert_not_called()

    def test_rendering_never_reaches_for_the_network(self):
        with patch("fedi.services.movies.fetch_ap_object") as fetch:
            movie = ensure_movie_from_note(self.note())

        self.assertIsNone(movie)
        fetch.assert_not_called()

    def test_an_unknown_address_is_fetched_and_then_remembered(self):
        with patch(
            "fedi.services.movies.fetch_ap_object", return_value=catalogue_object()
        ):
            movie = ensure_movie_from_note(self.note(), allow_fetch=True)

        self.assertEqual(movie, self.movie)
        self.assertTrue(MovieAlias.objects.filter(url=PEER_MOVIE, movie=movie).exists())

    def test_a_document_may_not_speak_for_another_address(self):
        impostor = catalogue_object(id="https://peer.example/movies/details/9/")

        with patch("fedi.services.movies.fetch_ap_object", return_value=impostor):
            movie = ensure_movie_from_note(self.note(), allow_fetch=True)

        self.assertIsNone(movie)

    def test_a_peer_pointing_back_at_us_settles_it_without_identifiers(self):
        here = f"https://example.com/movies/details/{self.movie.id}/"
        pointing_back = catalogue_object(
            imdb=None, tmdb_id=None, external_resources=[{"url": here}]
        )

        with patch("fedi.services.movies.fetch_ap_object", return_value=pointing_back):
            movie = ensure_movie_from_note(self.note(), allow_fetch=True)

        self.assertEqual(movie, self.movie)

    def test_a_movie_nobody_here_knows_is_created_from_what_the_peer_says(self):
        unknown = catalogue_object(
            id="https://peer.example/movies/details/9/",
            name="Stalker",
            imdb="tt0079944",
            tmdb_id=1398,
            external_resources=[{"url": "https://peer.example/movies/details/9/"}],
        )
        note = self.note("https://peer.example/movies/details/9/")

        with patch("fedi.services.movies.fetch_ap_object", return_value=unknown):
            movie = ensure_movie_from_note(note, allow_fetch=True)

        self.assertIsNotNone(movie)
        self.assertEqual(movie.tmdb_id, 1398)
        self.assertEqual(movie.imdb_id, "tt0079944")
        self.assertNotEqual(movie, self.movie)


class PublicAddressTests(TestCase):
    """An address out of a payload must not be dialled inside our own network."""

    def _resolving_to(self, address):
        return patch(
            "fedi.utils.socket.getaddrinfo",
            return_value=[(socket.AF_INET, None, None, "", (address, 443))],
        )

    def test_a_public_https_address_is_allowed(self):
        with self._resolving_to("93.184.216.34"):
            self.assertTrue(is_public_https_url("https://peer.example/movies/1/"))

    def test_plain_http_is_refused(self):
        with self._resolving_to("93.184.216.34"):
            self.assertFalse(is_public_https_url("http://peer.example/movies/1/"))

    def test_loopback_is_refused(self):
        with self._resolving_to("127.0.0.1"):
            self.assertFalse(is_public_https_url("https://peer.example/movies/1/"))

    def test_a_private_range_is_refused(self):
        with self._resolving_to("10.0.0.5"):
            self.assertFalse(is_public_https_url("https://peer.example/movies/1/"))

    def test_link_local_metadata_is_refused(self):
        with self._resolving_to("169.254.169.254"):
            self.assertFalse(is_public_https_url("https://peer.example/movies/1/"))

    def test_a_name_that_does_not_resolve_is_refused(self):
        with patch("fedi.utils.socket.getaddrinfo", side_effect=socket.gaierror):
            self.assertFalse(is_public_https_url("https://nowhere.example/movies/1/"))
