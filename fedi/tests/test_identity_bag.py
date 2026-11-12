"""Naming a title by every id it has, in both directions.

TMDB is what this catalogue is built on, but it is not what identity *is*: a
film TMDB has never listed still has to be nameable, and a peer that knows a
title under one catalogue's number has to land on the title this server holds
rather than on a second copy of it. These are the cases where that is the
difference between agreeing and quietly disagreeing.
"""

from unittest.mock import patch

from django.test import TestCase, override_settings

from fedi.services.movies import (
    movie_ap_object,
    movie_from_catalogue_object,
)
from fedi.services.tv import ensure_subject_from_note, tv_ap_object, tv_identity
from moviebuff.catalogues import SOURCE_MAPPING, SOURCE_PEER, SOURCE_TMDB, SOURCE_WIKIDATA
from movies.models import Movie, MovieAlias, MovieExternalId
from movies.selectors import resolve_movie
from tv.models import TvEpisode, TvExternalId, TvSeason, TvShow

PEER_PAGE = "https://peer.example/movies/details/4/"
MAL_URL = "https://myanimelist.net/anime/43"
TMDB_URL = "https://www.themoviedb.org/movie/9323"


def catalogue_object(**overrides):
    """The movie object a peer serves, carrying whatever ids it knows."""
    data = {
        "id": PEER_PAGE,
        "type": "Movie",
        "url": PEER_PAGE,
        "name": "Ghost in the Shell",
        "external_resources": [],
    }
    data.update(overrides)
    return data


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class MoviePublishesEveryIdTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.movie = Movie.objects.create(
            tmdb_id=9323,
            imdb_id="tt0113568",
            title="Ghost in the Shell",
            overview="",
            tmdb_poster_path="",
        )

    def test_the_object_carries_the_catalogues_beyond_tmdb_and_imdb(self):
        MovieExternalId.objects.create(
            movie=self.movie, provider="mal", value="43", source=SOURCE_MAPPING
        )
        MovieExternalId.objects.create(
            movie=self.movie, provider="anidb", value="61", source=SOURCE_MAPPING
        )

        urls = [r["url"] for r in movie_ap_object(self.movie)["external_resources"]]

        self.assertIn(TMDB_URL, urls)
        self.assertIn("https://www.imdb.com/title/tt0113568/", urls)
        self.assertIn(MAL_URL, urls)
        self.assertIn("https://anidb.net/anime/61", urls)

    def test_a_film_tmdb_never_listed_still_names_itself(self):
        orphan = Movie.objects.create(title="Doujin", overview="", tmdb_poster_path="")
        MovieExternalId.objects.create(
            movie=orphan, provider="mal", value="99999", source=SOURCE_MAPPING
        )

        urls = [r["url"] for r in movie_ap_object(orphan)["external_resources"]]

        self.assertEqual(urls, ["https://myanimelist.net/anime/99999"])

    def test_what_only_a_peer_said_is_believed_here_and_not_repeated(self):
        # A catalogue that files titles by these ids would take one peer's
        # mistake for this server's word.
        MovieExternalId.objects.create(
            movie=self.movie, provider="wikidata", value="Q1", source=SOURCE_PEER
        )

        urls = [r["url"] for r in movie_ap_object(self.movie)["external_resources"]]

        self.assertNotIn("https://www.wikidata.org/wiki/Q1", urls)
        self.assertEqual(resolve_movie("wikidata", "Q1"), self.movie)

    def test_the_best_source_speaks_for_a_catalogue_held_twice(self):
        # Whichever value sorts first is no rule at all.
        for value, source in (("1", SOURCE_WIKIDATA), ("2", SOURCE_MAPPING)):
            MovieExternalId.objects.create(
                movie=self.movie, provider="mal", value=value, source=source
            )

        urls = [r["url"] for r in movie_ap_object(self.movie)["external_resources"]]

        self.assertIn("https://myanimelist.net/anime/2", urls)
        self.assertNotIn("https://myanimelist.net/anime/1", urls)


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class MovieReadsEveryIdTests(TestCase):
    def setUp(self):
        tmdb = patch("fedi.services.movies.TMDbConnector")
        self.tmdb = tmdb.start().return_value
        self.addCleanup(tmdb.stop)
        self.tmdb.get_movie_details.return_value = {
            "id": 9323,
            "imdb_id": "tt0113568",
            "title": "Ghost in the Shell",
        }

    def test_a_peer_naming_a_film_by_an_id_we_hold_reaches_that_film(self):
        held = Movie.objects.create(
            tmdb_id=9323, title="Ghost in the Shell", overview="", tmdb_poster_path=""
        )
        MovieExternalId.objects.create(
            movie=held, provider="mal", value="43", source=SOURCE_MAPPING
        )

        found = movie_from_catalogue_object(catalogue_object(external_resources=[{"url": MAL_URL}]))

        self.assertEqual(found, held)
        self.assertEqual(Movie.objects.count(), 1)

    def test_the_ids_a_peer_publishes_are_filed_for_next_time(self):
        movie_from_catalogue_object(
            catalogue_object(tmdb_id=9323, external_resources=[{"url": MAL_URL}])
        )

        self.assertEqual(resolve_movie("mal", "43").tmdb_id, 9323)

    def test_a_film_named_by_no_number_tmdb_answers_for_is_not_catalogued(self):
        found = movie_from_catalogue_object(catalogue_object(external_resources=[{"url": MAL_URL}]))

        self.assertIsNone(found)
        self.assertFalse(Movie.objects.exists())

    def test_an_anchor_is_never_filed_on_the_secondary_table(self):
        # It belongs on the film's own row, and the database refuses it here.
        movie_from_catalogue_object(
            catalogue_object(
                tmdb_id=9323,
                imdb="tt0113568",
                external_resources=[{"url": TMDB_URL}],
            )
        )

        self.assertEqual(MovieExternalId.objects.count(), 0)
        self.assertEqual(Movie.objects.get().imdb_id, "tt0113568")

    def test_a_catalogue_address_is_not_remembered_as_a_peer_page(self):
        movie_from_catalogue_object(
            catalogue_object(
                external_resources=[{"url": TMDB_URL}, {"url": MAL_URL}, {"url": PEER_PAGE}]
            ),
            fetched_from=PEER_PAGE,
        )

        self.assertEqual([a.url for a in MovieAlias.objects.all()], [PEER_PAGE])

    def test_a_bag_naming_two_films_settles_on_the_surest_and_merges_neither(self):
        # A merge deletes a row; a stale id in somebody else's payload is not
        # grounds for that.
        anchored = Movie.objects.create(
            tmdb_id=9323, title="Ghost in the Shell", overview="", tmdb_poster_path=""
        )
        other = Movie.objects.create(title="Something else", overview="", tmdb_poster_path="")
        MovieExternalId.objects.create(movie=other, provider="mal", value="43")

        found = movie_from_catalogue_object(
            catalogue_object(external_resources=[{"url": MAL_URL}, {"url": TMDB_URL}])
        )

        self.assertEqual(found, anchored)
        self.assertEqual(Movie.objects.count(), 2)
        self.assertEqual(resolve_movie("mal", "43"), other)


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class ShowIdentityTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.show = TvShow.objects.create(tmdb_id=1396, title="Breaking Bad")

    def test_a_show_known_by_tmdb_alone_says_it_once(self):
        # Repeating the anchor under a second spelling would put it on every note
        # for nothing.
        self.assertEqual(tv_identity(self.show, "show"), {"type": "show", "tmdb_id": 1396})

    def test_a_show_with_other_ids_carries_them_all(self):
        TvExternalId.objects.create(
            show=self.show, provider="tvdb", value="81189", source=SOURCE_TMDB
        )

        identity = tv_identity(self.show, "show")

        self.assertEqual(identity["ids"], {"tmdb": 1396, "tvdb": "81189"})

    def test_what_only_a_peer_said_is_not_repeated_on_a_note_either(self):
        TvExternalId.objects.create(show=self.show, provider="tvmaze", value="169")

        self.assertNotIn("ids", tv_identity(self.show, "show"))

    def test_an_identifier_kept_under_a_wikidata_property_never_travels(self):
        # Kept to recognise the show by here; it has no address, and a hundred of
        # them would ride on every note.
        TvExternalId.objects.create(
            show=self.show, provider="tvdb", value="81189", source=SOURCE_TMDB
        )
        TvExternalId.objects.create(
            show=self.show, provider="P3138", value="2154", source=SOURCE_WIKIDATA
        )

        identity = tv_identity(self.show, "show")
        urls = [r["url"] for r in tv_ap_object(self.show, "show")["external_resources"]]

        self.assertEqual(identity["ids"], {"tmdb": 1396, "tvdb": "81189"})
        self.assertFalse([url for url in urls if "2154" in url])

    def test_the_object_publishes_the_addresses_of_all_of_them(self):
        TvExternalId.objects.create(
            show=self.show, provider="mal", value="43", source=SOURCE_MAPPING
        )

        urls = [r["url"] for r in tv_ap_object(self.show, "show")["external_resources"]]

        self.assertIn("https://www.themoviedb.org/tv/1396", urls)
        self.assertIn(MAL_URL, urls)

    def test_a_peer_naming_a_show_by_another_catalogue_reaches_it(self):
        TvExternalId.objects.create(show=self.show, provider="mal", value="43")

        found = ensure_subject_from_note(
            {"tv": {"type": "show", "ids": {"mal": "43"}}}, allow_fetch=False
        )

        self.assertEqual(found, self.show)

    def test_the_tmdb_id_a_note_has_always_carried_still_resolves_alone(self):
        found = ensure_subject_from_note(
            {"tv": {"type": "show", "tmdb_id": 1396}}, allow_fetch=False
        )

        self.assertEqual(found, self.show)

    def test_a_season_bound_to_an_id_does_not_stand_in_for_its_show(self):
        # The anime catalogues number a season as its own entry, so an id filed
        # against one must not answer a question asked about the series.
        season = TvSeason.objects.create(show=self.show, season_number=2)
        TvEpisode.objects.create(season=season, episode_number=1)
        TvExternalId.objects.create(season=season, provider="mal", value="43")

        found = ensure_subject_from_note(
            {"tv": {"type": "show", "ids": {"mal": "43"}}}, allow_fetch=False
        )

        self.assertIsNone(found)
