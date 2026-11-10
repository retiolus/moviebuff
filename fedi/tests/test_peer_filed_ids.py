"""An id filed on a peer's word never says which film a publication is about."""

from unittest.mock import patch

import requests
from django.test import TestCase, override_settings

from connectors.tmdb_connector import TmdbUnavailable
from fedi.models import FediRemoteActor, FediRemoteReview, ListItemUnmatched
from fedi.services.links import page_for_address
from fedi.services.movies import (
    ensure_movie_from_note,
    movie_from_catalogue_object,
    movie_from_reference,
    upsert_remote_review,
)
from fedi.services.remote_list_reading import work_named_by
from fedi.services.remote_sync import record_remote_activity
from fedi.shelves import peer_shelves
from moviebuff.catalogues import SOURCE_MAPPING, SOURCE_PEER, SOURCE_TMDB
from moviebuff.shelves import WATCHED
from movies.models import Movie, MovieAlias, MovieExternalId

MALLORY = "https://mal.example/users/mallory"
CAROL = "https://eggplant.place/users/carol"
SPIRITED_AWAY = "https://eggplant.place/movie/spirited-away"
MAL_199 = "https://myanimelist.net/anime/199"
TMDB_129 = "https://www.themoviedb.org/movie/129"
JUNK_TMDB_ID = 999999
TMDB_SAYS = {"id": 129, "title": "Spirited Away", "overview": "A tunnel."}
PUBLIC = "https://www.w3.org/ns/activitystreams#Public"


def document(*urls, address=SPIRITED_AWAY):
    """What a catalogue serves at its own address for a film, listing ``urls``."""
    return {
        "id": address,
        "type": "Movie",
        "name": "Spirited Away",
        "external_resources": [{"url": url} for url in urls],
    }


def tmdb_missing():
    response = requests.Response()
    response.status_code = 404
    return requests.HTTPError("404", response=response)


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class PeerFiledIdsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.mallory = FediRemoteActor.objects.create(
            id=MALLORY, username="mallory", host="mal.example", is_moviebuff=True
        )
        cls.carol = FediRemoteActor.objects.create(
            id=CAROL, username="carol", host="eggplant.place", is_catalogue=True
        )
        cls.junk = Movie.objects.create(
            tmdb_id=JUNK_TMDB_ID,
            title="Junk film",
            overview="Junk.",
            release_date="2000-01-01",
            tmdb_poster_path="/junk.jpg",
        )

    def plant(self):
        """Her proven note claims MAL 199 for a film she chose."""
        with patch("fedi.services.movies.TMDbConnector"):
            upsert_remote_review(
                self.mallory,
                {
                    "id": "https://mal.example/notes/1",
                    "type": "Note",
                    "attributedTo": MALLORY,
                    "movie": {
                        "tmdb_id": JUNK_TMDB_ID,
                        "external_resources": [{"url": MAL_199}],
                    },
                    "rating": 1.0,
                },
            )
        self.assertEqual(MovieExternalId.objects.get(provider="mal", value="199").movie, self.junk)

    def carols_review(self, *, fetched, tmdb=TMDB_SAYS):
        """An honest catalogue account reviews the film by its address alone."""
        with (
            patch("fedi.services.movies.fetch_ap_object", return_value=fetched) as read,
            patch("fedi.services.movies.TMDbConnector") as connector,
        ):
            connector.return_value.get_movie_details.side_effect = (
                tmdb if isinstance(tmdb, Exception) else None
            )
            connector.return_value.get_movie_details.return_value = tmdb
            filed = upsert_remote_review(
                self.carol,
                {
                    "id": "https://eggplant.place/notes/1",
                    "type": "Note",
                    "attributedTo": CAROL,
                    "tag": [{"type": "Movie", "href": SPIRITED_AWAY, "name": "Spirited Away"}],
                    "rating": 4.5,
                },
            )
        return filed, read, connector.return_value.get_movie_details

    def test_a_filed_id_loses_to_the_number_a_document_carries(self):
        self.plant()

        filed, _read, asked = self.carols_review(fetched=document(TMDB_129, MAL_199))

        asked.assert_called_with(129)
        self.assertEqual(filed.movie.tmdb_id, 129)
        self.assertEqual(filed.movie.title, "Spirited Away")
        self.assertEqual(MovieAlias.objects.get(url=SPIRITED_AWAY).movie.tmdb_id, 129)
        self.assertFalse(self.junk.aliases.exists())

    def test_the_next_note_at_that_address_finds_the_film_tmdb_named(self):
        self.plant()
        self.carols_review(fetched=document(TMDB_129, MAL_199))

        with patch("fedi.services.movies.fetch_ap_object", side_effect=AssertionError):
            found = movie_from_reference(SPIRITED_AWAY, allow_fetch=False)

        self.assertEqual(found.tmdb_id, 129)

    def test_a_filed_id_loses_on_a_lists_title_too(self):
        self.plant()

        with (
            patch(
                "fedi.services.remote_list_reading.fetch_ap_object",
                return_value=document(TMDB_129, MAL_199),
            ),
            patch("fedi.services.movies.TMDbConnector") as connector,
        ):
            connector.return_value.get_movie_details.return_value = TMDB_SAYS
            named = work_named_by(SPIRITED_AWAY, author_host="eggplant.place", allow_fetch=True)

        self.assertEqual(named.movie.tmdb_id, 129)
        self.assertEqual(MovieAlias.objects.get(url=SPIRITED_AWAY).movie.tmdb_id, 129)

    def test_a_filed_id_loses_to_a_notes_own_number(self):
        self.plant()
        note = {
            "id": "https://sibling.example/notes/1",
            "type": "Note",
            "movie": {"tmdb_id": 129, "external_resources": [{"url": MAL_199}]},
        }

        with patch("fedi.services.movies.TMDbConnector") as connector:
            connector.return_value.get_movie_details.return_value = TMDB_SAYS
            found = ensure_movie_from_note(note, allow_fetch=True)

        self.assertEqual(found.tmdb_id, 129)

    def test_a_page_drawing_such_a_note_shows_no_film_rather_than_hers(self):
        self.plant()
        note = {
            "id": "https://sibling.example/notes/1",
            "type": "Note",
            "movie": {"tmdb_id": 129, "external_resources": [{"url": MAL_199}]},
        }

        with patch("fedi.services.movies.TMDbConnector") as connector:
            self.assertIsNone(ensure_movie_from_note(note))

        connector.assert_not_called()

    def test_tmdb_down_keeps_the_question_open_rather_than_taking_her_word(self):
        self.plant()

        with self.assertRaises(TmdbUnavailable):
            self.carols_review(
                fetched=document(TMDB_129, MAL_199), tmdb=requests.ConnectionError("down")
            )

        self.assertFalse(MovieAlias.objects.exists())
        self.assertFalse(FediRemoteReview.objects.filter(remote_actor=self.carol).exists())

    def test_a_film_held_under_the_documents_number_wins_without_asking(self):
        self.plant()
        spirited = Movie.objects.create(
            tmdb_id=129,
            title="Spirited Away",
            overview="A tunnel.",
            release_date="2001-07-20",
            tmdb_poster_path="/s.jpg",
        )

        filed, _read, asked = self.carols_review(fetched=document(TMDB_129, MAL_199))

        asked.assert_not_called()
        self.assertEqual(filed.movie, spirited)

    def test_ids_this_server_established_are_believed_without_asking(self):
        for source in (SOURCE_TMDB, SOURCE_MAPPING):
            with self.subTest(source=source):
                MovieExternalId.objects.all().delete()
                MovieExternalId.objects.create(
                    movie=self.junk, provider="mal", value="199", source=source
                )
                with patch("fedi.services.movies.TMDbConnector") as connector:
                    found = ensure_movie_from_note(
                        {
                            "id": "https://sibling.example/notes/1",
                            "type": "Note",
                            "movie": {"tmdb_id": 129, "external_resources": [{"url": MAL_199}]},
                        },
                        allow_fetch=True,
                    )
                connector.return_value.get_movie_details.assert_not_called()
                self.assertEqual(found, self.junk)

    # With nothing else to go on

    def test_her_word_alone_names_no_film(self):
        self.plant()

        filed, _read, _asked = self.carols_review(
            fetched=document(MAL_199, "https://anilist.co/anime/199")
        )

        self.assertIsNone(filed)
        self.assertFalse(FediRemoteReview.objects.filter(remote_actor=self.carol).exists())
        self.assertFalse(MovieAlias.objects.exists())
        self.assertFalse(MovieExternalId.objects.filter(provider="anilist").exists())

    def test_tmdb_knowing_no_such_number_leaves_her_word_unbelieved(self):
        self.plant()

        filed, _read, asked = self.carols_review(
            fetched=document(TMDB_129, MAL_199), tmdb=tmdb_missing()
        )

        asked.assert_called_once_with(129)
        self.assertIsNone(filed)
        self.assertFalse(MovieAlias.objects.exists())

    def test_a_review_already_on_her_film_leaves_it_at_its_next_edit(self):
        self.plant()
        FediRemoteReview.objects.create(
            ap_id="https://eggplant.place/notes/1",
            remote_actor=self.carol,
            movie=self.junk,
            rating=4.5,
        )

        self.carols_review(fetched=document(MAL_199))

        self.assertFalse(FediRemoteReview.objects.filter(remote_actor=self.carol).exists())

    def test_a_notes_address_answers_when_its_ids_rest_on_her_word(self):
        self.plant()
        note = {
            "id": "https://eggplant.place/notes/2",
            "type": "Note",
            "movie": {"external_resources": [{"url": MAL_199}]},
            "tag": [{"type": "Movie", "href": SPIRITED_AWAY, "name": "Spirited Away"}],
        }

        with (
            patch("fedi.services.movies.fetch_ap_object", return_value=document(TMDB_129, MAL_199)),
            patch("fedi.services.movies.TMDbConnector") as connector,
        ):
            connector.return_value.get_movie_details.return_value = TMDB_SAYS
            found = ensure_movie_from_note(note, allow_fetch=True)

        self.assertEqual(found.tmdb_id, 129)

    def test_a_note_carrying_only_her_word_names_no_film_and_pairs_nothing(self):
        self.plant()
        note = {
            "id": "https://eggplant.place/notes/2",
            "type": "Note",
            "movie": {
                "external_resources": [{"url": MAL_199}, {"url": "https://anilist.co/anime/5"}]
            },
            "tag": [{"type": "Movie", "href": SPIRITED_AWAY, "name": "Spirited Away"}],
        }

        with patch("fedi.services.movies.fetch_ap_object", return_value=None):
            found = ensure_movie_from_note(note, allow_fetch=True)

        self.assertIsNone(found)
        self.assertFalse(MovieAlias.objects.exists())
        self.assertFalse(MovieExternalId.objects.filter(provider="anilist").exists())

    def test_a_page_drawing_a_note_carrying_only_her_word_shows_no_film(self):
        self.plant()

        found = ensure_movie_from_note(
            {
                "id": "https://sibling.example/notes/1",
                "type": "Note",
                "movie": {"external_resources": [{"url": MAL_199}]},
            }
        )

        self.assertIsNone(found)

    def test_a_list_title_on_her_word_alone_is_read_as_no_film(self):
        self.plant()

        with patch(
            "fedi.services.remote_list_reading.fetch_ap_object", return_value=document(MAL_199)
        ):
            named = work_named_by(SPIRITED_AWAY, author_host="eggplant.place", allow_fetch=True)

        self.assertIsNone(named.movie)
        self.assertEqual(named.unmatched, ListItemUnmatched.UNREADABLE)

    # The entry and the review of one note

    def delivered(self, actor, address, *, fetched, n=1):
        """Have ``actor``'s note about the title at ``address`` arrive, its document as given."""
        note = {
            "id": f"https://{actor.host}/notes/{n}",
            "type": "Note",
            "attributedTo": actor.id,
            "to": [PUBLIC],
            "tag": [{"type": "Movie", "href": address, "name": "Spirited Away"}],
            "movieAction": "watched",
            "rating": 4.5,
        }
        with (
            patch("fedi.services.movies.fetch_ap_object", return_value=fetched),
            patch("fedi.services.movies.TMDbConnector") as connector,
        ):
            connector.return_value.get_movie_details.return_value = TMDB_SAYS
            return record_remote_activity(
                actor.id,
                {
                    "id": f"{note['id']}/activity",
                    "type": "Create",
                    "actor": actor.id,
                    "object": note,
                },
            )

    def on_the_watched_shelf(self, actor):
        return [card["title"] for card in peer_shelves(actor)[WATCHED]]

    def test_a_film_a_sibling_numbered_is_neither_filed_nor_shelved_on_that_number(self):
        with patch("fedi.services.movies.TMDbConnector") as connector:
            connector.return_value.get_movie_details.return_value = TMDB_SAYS
            film = movie_from_catalogue_object(
                document(TMDB_129, MAL_199, address="https://a.example/m/1"),
                fetched_from="https://a.example/m/1",
            )
        self.assertEqual(MovieExternalId.objects.get(provider="mal").source, SOURCE_PEER)

        activity = self.delivered(self.carol, SPIRITED_AWAY, fetched=document(MAL_199))

        self.assertIsNone(activity.movie)
        self.assertFalse(FediRemoteReview.objects.filter(movie=film).exists())
        self.assertEqual(self.on_the_watched_shelf(self.carol), [])
        self.assertFalse(MovieAlias.objects.filter(url=SPIRITED_AWAY).exists())

    def test_a_film_this_server_numbered_is_filed_and_shelved_alike(self):
        MovieExternalId.objects.create(
            movie=self.junk, provider="mal", value="199", source=SOURCE_MAPPING
        )

        activity = self.delivered(self.carol, SPIRITED_AWAY, fetched=document(MAL_199))

        self.assertEqual(activity.movie, self.junk)
        self.assertEqual(FediRemoteReview.objects.get(remote_actor=self.carol).movie, self.junk)
        self.assertEqual(self.on_the_watched_shelf(self.carol), ["Junk film"])

    def test_a_film_tmdb_vouched_for_is_filed_and_shelved_alike(self):
        activity = self.delivered(self.carol, SPIRITED_AWAY, fetched=document(TMDB_129, MAL_199))

        film = FediRemoteReview.objects.get(remote_actor=self.carol).movie
        self.assertEqual(film.tmdb_id, 129)
        self.assertEqual(activity.movie, film)
        self.assertEqual(self.on_the_watched_shelf(self.carol), ["Spirited Away"])

    # Where a person looks at what is offered

    def test_a_pasted_address_still_opens_what_only_her_word_names(self):
        self.plant()

        with patch("fedi.services.links.fetch_ap_object", return_value=document(MAL_199)):
            page = page_for_address(SPIRITED_AWAY, reader=None, client_ip="192.0.2.1")

        self.assertEqual(page, self.junk.get_absolute_url())
        self.assertFalse(MovieAlias.objects.exists())

    def test_a_pasted_catalogue_address_still_opens_what_only_her_word_names(self):
        self.plant()

        page = page_for_address(MAL_199, reader=None, allow_fetch=False)

        self.assertEqual(page, self.junk.get_absolute_url())

    def test_a_pasted_address_tells_tmdb_being_down_from_her_word(self):
        self.plant()

        with (
            patch(
                "fedi.services.links.fetch_ap_object",
                return_value=document(TMDB_129, MAL_199),
            ),
            patch("fedi.services.movies.TMDbConnector") as connector,
        ):
            connector.return_value.get_movie_details.side_effect = requests.ConnectionError("down")
            page = page_for_address(SPIRITED_AWAY, reader=None, client_ip="192.0.2.1")

        self.assertIsNone(page)

    # What a note's own numbers still file

    def test_the_other_ids_of_a_note_are_filed_as_a_peers_word_when_it_arrives(self):
        self.plant()

        external = MovieExternalId.objects.get(provider="mal", value="199")

        self.assertEqual(external.source, SOURCE_PEER)

    def test_a_page_drawing_a_note_files_none_of_its_ids(self):
        ensure_movie_from_note(
            {
                "id": "https://mal.example/notes/1",
                "type": "Note",
                "movie": {"tmdb_id": JUNK_TMDB_ID, "external_resources": [{"url": MAL_199}]},
            }
        )

        self.assertFalse(MovieExternalId.objects.exists())
