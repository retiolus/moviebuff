"""Which addresses name an account, a film or a series this server can open."""

from unittest.mock import patch

import requests
from django.test import TestCase, override_settings

from fedi.models import FediRemoteActor
from fedi.services.links import FETCH_RATELIMIT, may_ask, page_for_address
from fedi.utils import HttpSignatureError
from fedi.utils_remote import remote_profile_url
from movies.models import Movie, MovieAlias
from notifications.tests.harness import a_member
from tv.models import TvShow

HERE = "https://example.com"
WORK = "https://neodb.social/movie/0NWnd19YM31Ze9WBXt1m0i"
TITLE = "Pirates of the Caribbean: The Curse of the Black Pearl"


def catalogue_entry(**overrides) -> dict:
    """The document a catalogue serves for the film at :data:`WORK`."""
    data = {
        "id": WORK,
        "type": "Movie",
        "url": WORK,
        "title": TITLE,
        "description": "A blacksmith and a pirate.",
        "external_resources": [
            {"url": "https://www.imdb.com/title/tt0325980/"},
            {"url": "https://www.themoviedb.org/movie/22"},
        ],
    }
    data.update(overrides)
    return data


@override_settings(ACTIVITYPUB_DOMAIN=HERE, ACTIVITYPUB_ENABLED=True)
class FindATitleByItsLinkTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.movie = Movie.objects.create(
            tmdb_id=22,
            imdb_id="tt0325980",
            title=TITLE,
            overview="A blacksmith and a pirate.",
            release_date="2003-07-09",
            tmdb_poster_path="/pirates.jpg",
        )
        cls.page = f"/movies/details/{cls.movie.id}/"

    def ask(self, address, *, document=None, **kwargs):
        with patch("fedi.services.links.fetch_ap_object", return_value=document) as fetch:
            return page_for_address(address, reader=None, **kwargs), fetch

    def test_a_catalogues_address_opens_the_film_it_names(self):
        page, fetch = self.ask(WORK, document=catalogue_entry())

        self.assertEqual(page, self.page)
        fetch.assert_called_once_with(WORK)

    def test_a_catalogues_address_opens_it_with_a_slash_on_the_end_too(self):
        # The tidied spelling is asked for as well, the one such a document is usually served
        # under.
        with patch("fedi.services.links.fetch_ap_object") as fetch:
            fetch.side_effect = [None, catalogue_entry()]
            page = page_for_address(f"{WORK}/", reader=None)

        self.assertEqual(page, self.page)
        self.assertEqual([call.args[0] for call in fetch.call_args_list], [f"{WORK}/", WORK])

    def test_a_film_this_server_never_held_is_catalogued_from_the_address(self):
        self.movie.delete()

        with (
            patch("fedi.services.links.fetch_ap_object", return_value=catalogue_entry()),
            patch("fedi.services.movies.TMDbConnector") as connector,
        ):
            connector.return_value.get_movie_details.return_value = {
                "id": 22,
                "title": TITLE,
                "release_date": "2003-07-09",
                "poster_path": "/pirates.jpg",
            }
            page = page_for_address(WORK, reader=None)

        catalogued = Movie.objects.get(tmdb_id=22)
        self.assertEqual(page, f"/movies/details/{catalogued.id}/")
        self.assertEqual(catalogued.title, TITLE)

    def test_a_film_tmdb_cannot_answer_for_opens_nothing_rather_than_failing(self):
        self.movie.delete()

        for address in (WORK, "https://www.themoviedb.org/movie/22"):
            with (
                self.subTest(address),
                patch("fedi.services.movies.TMDbConnector") as connector,
            ):
                connector.return_value.get_movie_details.side_effect = requests.Timeout("slow")
                page, _fetch = self.ask(address, document=catalogue_entry())
                self.assertIsNone(page)
        self.assertFalse(Movie.objects.exists())

    def test_a_catalogue_number_in_the_address_needs_nobody_asked(self):
        for address in (
            "https://www.themoviedb.org/movie/22",
            "https://themoviedb.org/movie/22",
            "https://www.imdb.com/title/tt0325980/",
        ):
            page, fetch = self.ask(address)
            self.assertEqual(page, self.page, address)
            fetch.assert_not_called()

    def test_a_series_is_opened_by_its_catalogue_number(self):
        show = TvShow.objects.create(tmdb_id=1396, title="Breaking Bad")

        page, fetch = self.ask("https://www.themoviedb.org/tv/1396")

        self.assertEqual(page, f"/tv/show/{show.id}/")
        fetch.assert_not_called()

    def test_a_series_a_catalogue_names_opens_the_show(self):
        show = TvShow.objects.create(tmdb_id=1396, title="Breaking Bad")
        document = {
            "id": "https://neodb.social/tv/2gFXcNWmy0eKPHDF25QOoq",
            "type": "TVShow",
            "title": "Breaking Bad",
            "external_resources": [{"url": "https://www.themoviedb.org/tv/1396"}],
        }

        page, _ = self.ask(document["id"], document=document)

        self.assertEqual(page, f"/tv/show/{show.id}/")

    def test_our_own_page_for_a_film_is_its_own_answer(self):
        page, fetch = self.ask(f"{HERE}/movies/details/{self.movie.id}/")

        self.assertEqual(page, self.page)
        fetch.assert_not_called()

    def test_an_address_already_paired_with_a_film_opens_it(self):
        MovieAlias.objects.create(movie=self.movie, url="https://peer.example/movies/details/4/")

        page, fetch = self.ask("https://peer.example/movies/details/4/")

        self.assertEqual(page, self.page)
        fetch.assert_not_called()

    def test_a_book_is_not_a_film_however_it_is_catalogued(self):
        page, _ = self.ask(
            "https://neodb.social/book/1",
            document={"id": "https://neodb.social/book/1", "type": "Edition", "title": "Dune"},
        )

        self.assertIsNone(page)

    def test_a_document_speaking_for_another_address_is_refused(self):
        page, _ = self.ask("https://neodb.social/movie/9", document=catalogue_entry())

        self.assertIsNone(page)

    def test_nothing_is_asked_of_a_stranger_unless_a_link_was_pasted(self):
        # A few words with a dot in them are a title, not an invitation to dial somebody's server.
        page, fetch = self.ask("neodb.social/movie/0NWnd19YM31Ze9WBXt1m0i", allow_fetch=False)

        self.assertIsNone(page)
        fetch.assert_not_called()

    def test_a_client_is_held_off_once_it_has_asked_enough(self):
        ip = "198.51.100.7"
        self.assertTrue(all(may_ask(ip) for _ in range(FETCH_RATELIMIT)))

        page, fetch = self.ask(WORK, document=catalogue_entry(), client_ip=ip)

        self.assertIsNone(page)
        fetch.assert_not_called()

    def test_a_title_is_not_an_address(self):
        for query in ("Fight Club", "S.W.A.T.", ""):
            page, fetch = self.ask(query)
            self.assertIsNone(page, query)
            fetch.assert_not_called()


PEER = "https://peer.test"


def an_account(name: str, **overrides) -> dict:
    """The document a peer serves for one of its accounts."""
    return {
        "id": f"{PEER}/users/{name}",
        "type": "Person",
        "preferredUsername": name,
        "url": f"{PEER}/@{name}",
        "inbox": f"{PEER}/users/{name}/inbox",
        **overrides,
    }


@override_settings(ACTIVITYPUB_DOMAIN=HERE, ACTIVITYPUB_ENABLED=True)
class FindAnAccountByItsLinkTests(TestCase):
    def ask(self, address, *, document=None, actor=None):
        with (
            patch("fedi.services.links.fetch_ap_object", return_value=document) as fetch,
            patch("fedi.services.links.fetch_actor", return_value=actor or document) as read,
        ):
            return page_for_address(address, reader=None), fetch, read

    def test_a_member_s_address_opens_their_page(self):
        a_member("alice")

        page, fetch, _ = self.ask(f"{HERE}/users/alice")

        self.assertEqual(page, "/users/alice")
        fetch.assert_not_called()

    def test_a_peer_s_account_kept_here_opens_by_either_of_its_addresses(self):
        FediRemoteActor.objects.create(
            id=f"{PEER}/users/bob", username="bob", host="peer.test", profile_url=f"{PEER}/@bob"
        )
        for address in (f"{PEER}/users/bob", f"{PEER}/@bob", f"{PEER}/@bob/"):
            with self.subTest(address):
                page, fetch, _ = self.ask(address)

                self.assertEqual(page, remote_profile_url("peer.test", "bob"))
                fetch.assert_not_called()

    def test_a_profile_page_never_seen_is_read_from_its_account(self):
        page, _, read = self.ask(f"{PEER}/@carol", document=an_account("carol"))

        self.assertEqual(page, remote_profile_url("peer.test", "carol"))
        read.assert_called_once_with(f"{PEER}/users/carol")
        self.assertTrue(FediRemoteActor.objects.filter(id=f"{PEER}/users/carol").exists())

    def test_an_account_another_server_speaks_for_is_refused(self):
        document = an_account("carol", id="https://elsewhere.test/users/carol")

        page, _, read = self.ask(f"{PEER}/@carol", document=document)

        self.assertIsNone(page)
        read.assert_not_called()

    def test_an_account_that_cannot_be_read_opens_nothing(self):
        with (
            patch("fedi.services.links.fetch_ap_object", return_value=an_account("carol")),
            patch("fedi.services.links.fetch_actor", side_effect=HttpSignatureError("gone")),
        ):
            page = page_for_address(f"{PEER}/@carol", reader=None)

        self.assertIsNone(page)
