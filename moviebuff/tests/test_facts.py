"""The facts panel: what it says, and everything it refuses to say."""

import datetime

from django.test import SimpleTestCase, TestCase
from django.utils import translation

from moviebuff.facts import flag, money, movie_facts, show_facts
from movies.models import Movie
from tv.models import TvShow


def _row(rows, key):
    return next((row for row in rows if row["key"] == key), None)


def _texts(rows, key):
    row = _row(rows, key)
    return [value.get("text") for value in row["values"]] if row else []


class MoneyTests(SimpleTestCase):
    def test_a_figure_is_grouped_and_signed(self):
        self.assertEqual(money(465516248), "$465,516,248")

    def test_zero_is_no_figure_at_all(self):
        # TMDB writes an unknown budget as zero, so a zero cannot be published
        # as a fact: it would claim a film cost nothing to make.
        self.assertEqual(money(0), "")

    def test_a_missing_or_unreadable_figure_says_nothing(self):
        self.assertEqual(money(None), "")
        self.assertEqual(money("not a number"), "")

    def test_a_figure_stored_as_a_string_still_reads(self):
        # The legacy budget column is text, and holds its digits as one.
        self.assertEqual(money("103000000"), "$103,000,000")


class FlagTests(SimpleTestCase):
    def test_a_country_code_becomes_its_flag(self):
        self.assertEqual(flag("US"), "\U0001f1fa\U0001f1f8")
        self.assertEqual(flag("jp"), "\U0001f1ef\U0001f1f5")

    def test_anything_that_is_not_a_country_code_draws_nothing(self):
        for value in ("", None, "USA", "1", "U1"):
            self.assertEqual(flag(value), "")


class MovieFactsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.movie = Movie.objects.create(
            tmdb_id=98,
            title="Gladiator",
            original_title="Gladiator",
            overview="A general becomes a slave.",
            release_date=datetime.date(2000, 5, 5),
            physical_release_date=datetime.date(2000, 11, 21),
            status="Released",
            original_language="en",
            budget="103000000",
            revenue=465516248,
            production_countries=[
                {"code": "GB", "name": "United Kingdom"},
                {"code": "US", "name": "United States of America"},
            ],
            studios=["Universal Pictures", "Scott Free Productions"],
            tmdb_poster_path="/poster.jpg",
        )

    def test_the_panel_holds_the_record_of_the_film(self):
        rows = movie_facts(self.movie)

        self.assertEqual(_texts(rows, "revenue"), ["$465,516,248"])
        self.assertEqual(_texts(rows, "budget"), ["$103,000,000"])
        self.assertEqual(_texts(rows, "language"), ["English"])
        self.assertEqual(_texts(rows, "countries"), ["United Kingdom", "United States"])
        self.assertEqual(_texts(rows, "studios"), ["Universal Pictures", "Scott Free Productions"])

    def test_a_country_carries_its_flag(self):
        countries = _row(movie_facts(self.movie), "countries")["values"]

        self.assertEqual(countries[0]["flag"], "\U0001f1ec\U0001f1e7")

    def test_the_releases_are_dated_and_named_by_kind(self):
        releases = _row(movie_facts(self.movie), "release_dates")["values"]

        # Theatrical and physical are known, digital is not — and the row shows
        # the two it has rather than a blank line for the third.
        self.assertEqual(len(releases), 2)
        self.assertEqual(releases[0]["date"], datetime.date(2000, 5, 5))
        self.assertEqual(releases[0]["icon"], "ticket-perforated")
        self.assertEqual(releases[1]["date"], datetime.date(2000, 11, 21))

    def test_an_original_title_that_matches_the_title_is_not_a_fact(self):
        self.assertIsNone(_row(movie_facts(self.movie), "original_title"))

    def test_an_original_title_that_differs_is_worth_the_row(self):
        # An original title in another language than the title is read in: a
        # reader in the film's own language is shown that title as the title.
        self.movie.original_title = "Le Gladiateur"
        self.movie.original_language = "fr"

        self.assertEqual(_texts(movie_facts(self.movie), "original_title"), ["Le Gladiateur"])

    def test_a_bare_record_produces_no_rows_at_all(self):
        bare = Movie.objects.create(tmdb_id=1, title="Unknown", overview="", tmdb_poster_path="")

        self.assertEqual(movie_facts(bare), [])

    def test_the_status_is_told_in_the_reader_s_language(self):
        with translation.override("fr"):
            self.assertEqual(_texts(movie_facts(self.movie), "status"), ["Sorti"])

    def test_a_country_is_named_in_the_reader_s_language_and_an_unknown_code_as_tmdb_did(self):
        self.movie.production_countries = [
            {"code": "CN", "name": "China"},
            {"code": "SU", "name": "Soviet Union"},
            {"code": "QQ", "name": "Nowhere"},
        ]
        with translation.override("fr"):
            self.assertEqual(
                _texts(movie_facts(self.movie), "countries"),
                ["Chine", "URSS, Union des républiques socialistes soviétiques", "Nowhere"],
            )

    def test_a_language_django_does_not_know_is_named_by_iso(self):
        self.movie.original_language = "cn"
        self.movie.original_title = "Wong Fei-hung"
        with translation.override("fr"):
            self.assertEqual(_texts(movie_facts(self.movie), "language"), ["Chinois Yue"])

    def test_a_status_tmdb_invents_later_is_shown_rather_than_dropped(self):
        self.movie.status = "Remastered"

        self.assertEqual(_texts(movie_facts(self.movie), "status"), ["Remastered"])


class ShowFactsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.show = TvShow.objects.create(
            tmdb_id=37854,
            title="One Piece",
            original_title="ワンピース",
            first_air_date=datetime.date(1999, 10, 20),
            next_air_date=datetime.date(2026, 8, 16),
            status="Returning Series",
            episode_runtime=24,
            original_language="ja",
            is_anime=True,
            production_countries=[{"code": "JP", "name": "Japan"}],
            networks=["Fuji TV", "Tokai Television Broadcasting"],
        )

    def test_the_panel_holds_the_record_of_the_series(self):
        rows = show_facts(self.show)

        self.assertEqual(_texts(rows, "original_title"), ["ワンピース"])
        self.assertEqual(_texts(rows, "series_type"), ["Anime"])
        self.assertEqual(_texts(rows, "runtime"), ["24 minutes"])
        self.assertEqual(_texts(rows, "language"), ["Japanese"])
        self.assertEqual(_texts(rows, "countries"), ["Japan"])
        self.assertEqual(_texts(rows, "networks"), ["Fuji TV", "Tokai Television Broadcasting"])

    def test_both_air_dates_are_dates_the_page_can_localise(self):
        rows = show_facts(self.show)

        first = _row(rows, "first_air_date")["values"][0]
        upcoming = _row(rows, "next_air_date")["values"][0]

        self.assertEqual(first["date"], datetime.date(1999, 10, 20))
        self.assertEqual(upcoming["date"], datetime.date(2026, 8, 16))

    def test_a_series_that_is_not_anime_carries_no_type_row(self):
        self.show.is_anime = False

        self.assertIsNone(_row(show_facts(self.show), "series_type"))

    def test_a_show_with_nothing_scheduled_carries_no_next_air_date(self):
        self.show.next_air_date = None

        self.assertIsNone(_row(show_facts(self.show), "next_air_date"))
