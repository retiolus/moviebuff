import socket
from unittest.mock import patch

import requests
from django.test import SimpleTestCase, TestCase, override_settings

from connectors.tmdb_connector import TMDbConnector, TmdbUnavailable
from fedi.models import FediRemoteActor, FediRemoteReview
from fedi.services.movies import ensure_movie_from_note, upsert_remote_review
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


def tmdb_answering(status):
    """What tmdbsimple raises when TMDB answers ``status``."""
    response = requests.Response()
    response.status_code = status
    return requests.HTTPError(f"{status}", response=response)


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class MovieReferenceResolutionTests(TestCase):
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
        with patch("fedi.services.movies.fetch_ap_object", return_value=catalogue_object()):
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

    def unknown(self, **overrides):
        """Return a peer's document for a film nobody here holds."""
        return catalogue_object(
            **{
                "id": "https://peer.example/movies/details/9/",
                "name": "Not Stalker at all",
                "imdb": "tt0079944",
                "tmdb_id": 1398,
                "external_resources": [{"url": "https://peer.example/movies/details/9/"}],
                **overrides,
            }
        )

    def read(self, document, *, tmdb=None, by_imdb=None):
        """Resolve a note pointing at ``document``, with TMDB answering ``tmdb``."""
        note = self.note(document["id"])
        with (
            patch("fedi.services.movies.fetch_ap_object", return_value=document),
            patch("fedi.services.movies.TMDbConnector") as connector,
        ):
            connector.return_value.get_movie_details.return_value = tmdb
            connector.return_value.find_movie_by_imdb.return_value = by_imdb
            if isinstance(tmdb, Exception):
                connector.return_value.get_movie_details.side_effect = tmdb
            return ensure_movie_from_note(note, allow_fetch=True)

    STALKER = {"id": 1398, "imdb_id": "tt0079944", "title": "Stalker", "overview": "The Zone."}

    def test_a_movie_nobody_here_knows_is_catalogued_as_tmdb_describes_it(self):
        movie = self.read(self.unknown(), tmdb=self.STALKER)

        self.assertNotEqual(movie, self.movie)
        self.assertEqual((movie.tmdb_id, movie.imdb_id), (1398, "tt0079944"))
        self.assertEqual((movie.title, movie.overview), ("Stalker", "The Zone."))

    def test_a_movie_named_by_its_imdb_number_alone_is_looked_up_on_tmdb(self):
        movie = self.read(self.unknown(tmdb_id=None), tmdb=self.STALKER, by_imdb=1398)

        self.assertEqual((movie.tmdb_id, movie.title), (1398, "Stalker"))

    def test_no_movie_is_catalogued_from_a_number_tmdb_does_not_answer_for(self):
        cases = {
            "no number": (self.unknown(tmdb_id=None, imdb=None), self.STALKER),
            "unknown to tmdb": (self.unknown(), tmdb_answering(404)),
            "another film": (self.unknown(), {**self.STALKER, "id": 1399}),
        }
        for case, (document, answer) in cases.items():
            with self.subTest(case):
                self.assertIsNone(self.read(document, tmdb=answer))
        self.assertEqual(list(Movie.objects.all()), [self.movie])

    def test_another_servers_address_in_a_document_is_not_remembered(self):
        neodb = "https://neodb.social/movie/the-godfather"
        document = self.unknown(
            external_resources=[
                {"url": neodb},
                {"url": "https://peer.example/movies/details/9/"},
                {"url": "https://peer.example/m/9"},
            ]
        )

        movie = self.read(document, tmdb=self.STALKER)

        self.assertFalse(MovieAlias.objects.filter(url=neodb).exists())
        self.assertEqual(
            set(MovieAlias.objects.filter(movie=movie).values_list("url", flat=True)),
            {"https://peer.example/movies/details/9/", "https://peer.example/m/9"},
        )

    def test_tmdb_not_answering_is_not_taken_for_an_unknown_film(self):
        for trouble in (requests.ConnectionError("down"), tmdb_answering(429), tmdb_answering(401)):
            with self.subTest(trouble=trouble), self.assertRaises(TmdbUnavailable):
                self.read(self.unknown(), tmdb=trouble)
        self.assertEqual(list(Movie.objects.all()), [self.movie])

    ELSEWHERE = "https://neodb.social/movie/the-godfather"

    def own_numbers(self, *, note_id, tmdb_id, href):
        """A note naming its film by its own numbers and pointing at ``href``."""
        return {
            "id": note_id,
            "type": "Note",
            "movie": {"tmdb_id": tmdb_id},
            "tag": [{"type": "Movie", "href": href, "name": "Gladiator"}],
        }

    def test_a_notes_own_numbers_pair_no_other_servers_address(self):
        note = self.own_numbers(
            note_id="https://mal.example/notes/1", tmdb_id=98, href=self.ELSEWHERE
        )

        self.assertEqual(ensure_movie_from_note(note, allow_fetch=True), self.movie)

        self.assertFalse(MovieAlias.objects.filter(url=self.ELSEWHERE).exists())
        later = {**self.note(self.ELSEWHERE), "id": "https://neodb.social/notes/2"}
        self.assertIsNone(ensure_movie_from_note(later))

    def test_a_notes_own_numbers_pair_an_address_on_its_own_server(self):
        note = self.own_numbers(note_id="https://peer.example/notes/1", tmdb_id=98, href=PEER_MOVIE)

        ensure_movie_from_note(note, allow_fetch=True)

        self.assertTrue(MovieAlias.objects.filter(url=PEER_MOVIE, movie=self.movie).exists())

    def test_a_page_drawing_a_note_files_nothing_the_note_says(self):
        # A page draws answers whose address nobody checked against their sender.
        note = self.own_numbers(
            note_id="https://neodb.social/notes/1", tmdb_id=98, href=self.ELSEWHERE
        )
        note["movie"]["external_resources"] = [{"url": "https://trakt.tv/movies/the-godfather"}]

        self.assertEqual(ensure_movie_from_note(note), self.movie)

        self.assertFalse(MovieAlias.objects.exists())
        self.assertFalse(self.movie.external_ids.exists())

    def test_a_notes_own_numbers_catalogue_a_film_only_as_tmdb_vouches_for_it(self):
        note = {"id": "https://peer.example/notes/1", "type": "Note", "movie": {"tmdb_id": 1398}}

        with patch("fedi.services.movies.TMDbConnector") as connector:
            self.assertIsNone(ensure_movie_from_note(note))
            connector.assert_not_called()
            connector.return_value.get_movie_details.side_effect = tmdb_answering(404)
            self.assertIsNone(ensure_movie_from_note(note, allow_fetch=True))
            self.assertEqual(list(Movie.objects.all()), [self.movie])
            connector.return_value.get_movie_details.side_effect = None
            connector.return_value.get_movie_details.return_value = self.STALKER
            movie = ensure_movie_from_note(note, allow_fetch=True)

        self.assertEqual((movie.tmdb_id, movie.title), (1398, "Stalker"))

    def test_an_entry_stays_as_it_was_while_tmdb_cannot_answer_for_its_new_film(self):
        bob = FediRemoteActor.objects.create(
            id="https://peer.example/users/bob", username="bob", host="peer.example"
        )
        entry = FediRemoteReview.objects.create(
            ap_id="https://peer.example/notes/1", remote_actor=bob, movie=self.movie, rating=4.0
        )
        edited = {"id": entry.ap_id, "type": "Note", "movie": {"tmdb_id": 1398}, "rating": 2.0}

        with patch("fedi.services.movies.TMDbConnector") as connector:
            connector.return_value.get_movie_details.side_effect = requests.Timeout("slow")
            with self.assertRaises(TmdbUnavailable):
                upsert_remote_review(bob, edited)

        entry.refresh_from_db()
        self.assertEqual((entry.movie, entry.rating), (self.movie, 4.0))


class TmdbFindTests(SimpleTestCase):
    @patch("connectors.tmdb_connector.tmdb")
    def test_an_imdb_number_is_asked_of_tmdbs_find(self, tmdb):
        tmdb.Find.return_value.info.return_value = {"movie_results": [{"id": 1398}]}

        self.assertEqual(TMDbConnector(api_key="k").find_movie_by_imdb("tt0079944"), 1398)
        tmdb.Find.assert_called_once_with("tt0079944")
        tmdb.Find.return_value.info.assert_called_once_with(external_source="imdb_id")

    @patch("connectors.tmdb_connector.tmdb")
    def test_an_imdb_number_naming_no_film_finds_nothing(self, tmdb):
        tmdb.Find.return_value.info.return_value = {"movie_results": [], "tv_results": [{}]}

        self.assertIsNone(TMDbConnector(api_key="k").find_movie_by_imdb("tt0903747"))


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
