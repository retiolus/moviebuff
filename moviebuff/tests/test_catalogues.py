"""The one table that spells a catalogue address, read in both directions.

The module's whole claim is that what this server writes it can read back. An
address written and not recognised is an identity silently dropped, and that
failure stays invisible until two servers disagree about what a note is about —
so the round trip is asserted for every catalogue rather than for the two that
happened to be wired first.
"""

from django.test import SimpleTestCase

from moviebuff.catalogues import (
    CATALOGUES,
    MOVIE,
    SOURCE_MANUAL,
    SOURCE_MAPPING,
    SOURCE_PEER,
    SOURCE_TMDB,
    SOURCE_WIKIDATA,
    TV,
    catalogue_url,
    catalogue_urls,
    ids_in,
    outranks,
)

# What a plausible id looks like at each catalogue that does not number plainly.
SHAPED = {
    "imdb": "tt0113568",
    "trakt": "ghost-in-the-shell-1995",
    "wikidata": "Q128518",
    "letterboxd": "gladiator-2000",
    "rottentomatoes": "gladiator",
    "metacritic": "gladiator",
}
PLAIN = "199"


def value_for(provider):
    return SHAPED.get(provider, PLAIN)


class RoundTripTests(SimpleTestCase):
    def test_every_address_this_server_writes_it_reads_back(self):
        for kind, catalogues in CATALOGUES.items():
            for provider in catalogues:
                value = value_for(provider)
                with self.subTest(kind=kind, provider=provider):
                    url = catalogue_url(kind, provider, value)
                    self.assertIsNotNone(url)
                    self.assertEqual(ids_in(kind, [url]), {provider: value})

    def test_a_film_and_a_series_are_not_read_at_the_same_address(self):
        # The two catalogues that separate them do so in the path, and reading
        # one as the other would file a series under a film's number.
        for provider in ("tmdb", "trakt", "tvdb", "allocine", "rottentomatoes", "metacritic"):
            movie_url = catalogue_url(MOVIE, provider, value_for(provider))
            tv_url = catalogue_url(TV, provider, value_for(provider))
            with self.subTest(provider=provider):
                self.assertNotEqual(movie_url, tv_url)
                self.assertEqual(ids_in(TV, [movie_url]), {})
                self.assertEqual(ids_in(MOVIE, [tv_url]), {})

    def test_the_anime_catalogues_read_the_same_either_way(self):
        # They make no distinction between a film and a series, which is what
        # lets a season of a show carry one of their numbers.
        for provider in ("mal", "anidb", "anilist", "kitsu"):
            url = catalogue_url(MOVIE, provider, PLAIN)
            with self.subTest(provider=provider):
                self.assertEqual(ids_in(TV, [url]), {provider: PLAIN})


class PrecedenceTests(SimpleTestCase):
    """Who wins when two writers pair the same id with different titles."""

    def test_a_correction_made_by_hand_beats_everything(self):
        # A correction the next refresh undid would not be a correction.
        for other in (SOURCE_TMDB, SOURCE_MAPPING, SOURCE_WIKIDATA, SOURCE_PEER):
            with self.subTest(other=other):
                self.assertTrue(outranks(SOURCE_MANUAL, other))

    def test_what_this_server_established_beats_what_a_peer_says(self):
        self.assertTrue(outranks(SOURCE_TMDB, SOURCE_PEER))
        self.assertTrue(outranks(SOURCE_MAPPING, SOURCE_PEER))
        self.assertTrue(outranks(SOURCE_TMDB, SOURCE_MAPPING))

    def test_wikidata_fills_gaps_and_overturns_nothing_this_server_established(self):
        # Anybody may edit it, and the anime tables file a number per season
        # where Wikidata often puts it on the whole series.
        self.assertTrue(outranks(SOURCE_TMDB, SOURCE_WIKIDATA))
        self.assertTrue(outranks(SOURCE_MAPPING, SOURCE_WIKIDATA))
        self.assertTrue(outranks(SOURCE_WIKIDATA, SOURCE_PEER))

    def test_equal_standing_leaves_what_is_recorded_alone(self):
        # Otherwise the last writer would win, which is no rule at all.
        for source in (SOURCE_MANUAL, SOURCE_TMDB, SOURCE_MAPPING, SOURCE_WIKIDATA, SOURCE_PEER):
            with self.subTest(source=source):
                self.assertFalse(outranks(source, source))

    def test_a_source_nobody_has_ranked_displaces_nothing(self):
        self.assertFalse(outranks("weather-station", SOURCE_PEER))
        self.assertTrue(outranks(SOURCE_PEER, "weather-station"))

    def test_two_unranked_sources_still_leave_the_first_alone(self):
        self.assertFalse(outranks("one", "other"))


class ReadingTests(SimpleTestCase):
    def test_an_address_naming_no_catalogue_is_passed_over(self):
        # Usually a peer's own page, which is remembered as an address instead.
        self.assertEqual(ids_in(MOVIE, ["https://peer.example/movies/details/4/"]), {})

    def test_the_host_is_read_with_or_without_its_www(self):
        for url in (
            "https://myanimelist.net/anime/199",
            "https://www.myanimelist.net/anime/199",
            "http://myanimelist.net/anime/199",
        ):
            with self.subTest(url=url):
                self.assertEqual(ids_in(MOVIE, [url]), {"mal": "199"})

    def test_a_slug_after_the_number_does_not_take_it_with_it(self):
        self.assertEqual(
            ids_in(MOVIE, ["https://www.themoviedb.org/movie/128-mononoke-hime"]),
            {"tmdb": "128"},
        )

    def test_the_first_address_naming_a_catalogue_wins(self):
        found = ids_in(
            MOVIE,
            [
                "https://myanimelist.net/anime/199",
                "https://myanimelist.net/anime/4242",
            ],
        )

        self.assertEqual(found, {"mal": "199"})

    def test_a_wikidata_item_is_read_at_its_page_and_at_its_entity(self):
        for url in (
            "https://www.wikidata.org/wiki/Q128518",
            "http://www.wikidata.org/entity/Q128518",
        ):
            with self.subTest(url=url):
                self.assertEqual(ids_in(TV, [url]), {"wikidata": "Q128518"})

    def test_what_is_not_a_string_is_stepped_over(self):
        self.assertEqual(ids_in(MOVIE, [None, "", 42, {}]), {})

    def test_an_address_read_at_the_wrong_host_is_refused(self):
        self.assertEqual(ids_in(MOVIE, ["https://evil.example/myanimelist.net/anime/199"]), {})


class WritingTests(SimpleTestCase):
    def test_a_catalogue_this_server_has_no_address_for_says_nothing(self):
        # A Wikidata property number, which is kept and never published.
        self.assertIsNone(catalogue_url(MOVIE, "P2603", "1"))
        self.assertIsNone(catalogue_url(TV, "letterboxd", "1"))
        self.assertIsNone(catalogue_url("book", "mal", "1"))

    def test_a_missing_value_is_not_written_as_an_empty_address(self):
        self.assertIsNone(catalogue_url(MOVIE, "mal", None))
        self.assertIsNone(catalogue_url(MOVIE, "mal", ""))

    def test_the_order_asked_for_is_the_order_published(self):
        urls = catalogue_urls(MOVIE, {"mal": "199", "tmdb": "128"})

        self.assertEqual(
            urls,
            [
                "https://myanimelist.net/anime/199",
                "https://www.themoviedb.org/movie/128",
            ],
        )

    def test_a_catalogue_with_no_address_drops_out_of_the_list(self):
        urls = catalogue_urls(MOVIE, {"P2603": "1", "tmdb": "128"})

        self.assertEqual(urls, ["https://www.themoviedb.org/movie/128"])
