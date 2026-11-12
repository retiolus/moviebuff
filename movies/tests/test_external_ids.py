"""What a film's identity is anchored on, and what a second catalogue's id may do.

The movie side of the rule ``tv`` already holds: the anchors live on the row, the
ids other catalogues give the same film live beside it, and one id never names
two films.
"""

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.test import TestCase

from movies.models import Movie, MovieExternalId
from movies.selectors import resolve_movie
from movies.services import remember_external_id


class MovieAnchorTests(TestCase):
    """``Movie.tmdb_id`` names one film, and says so through the database."""

    def test_a_tmdb_id_cannot_name_two_films(self):
        Movie.objects.create(tmdb_id=98, title="Gladiator")
        with self.assertRaises(IntegrityError):
            Movie.objects.create(tmdb_id=98, title="Gladiator (again)")

    def test_films_without_a_tmdb_id_do_not_collide(self):
        # A film catalogued from a peer that named no TMDB id is still a film;
        # uniqueness constrains the ids given, never their absence.
        Movie.objects.create(tmdb_id=None, title="Unnumbered")
        Movie.objects.create(tmdb_id=None, title="Also unnumbered")
        self.assertEqual(Movie.objects.filter(tmdb_id=None).count(), 2)


class RememberExternalIdTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.movie = Movie.objects.create(tmdb_id=129, title="Spirited Away")

    def test_an_id_filed_once_resolves(self):
        remember_external_id(self.movie, "mal", 199)
        self.assertEqual(resolve_movie("mal", 199), self.movie)

    def test_filing_the_same_id_twice_is_one_row(self):
        remember_external_id(self.movie, "mal", 199)
        remember_external_id(self.movie, "mal", 199)
        self.assertEqual(MovieExternalId.objects.filter(provider="mal").count(), 1)

    def test_the_first_binding_wins(self):
        other = Movie.objects.create(tmdb_id=130, title="Not Spirited Away")
        remember_external_id(self.movie, "mal", 199)
        remember_external_id(other, "mal", 199)
        self.assertEqual(resolve_movie("mal", 199), self.movie)

    def test_an_empty_value_files_nothing(self):
        self.assertIsNone(remember_external_id(self.movie, "mal", ""))
        self.assertIsNone(remember_external_id(self.movie, "mal", None))
        self.assertFalse(MovieExternalId.objects.exists())

    def test_a_canonical_anchor_is_refused(self):
        for provider in ("tmdb", "imdb"):
            with self.assertRaises(ValueError):
                remember_external_id(self.movie, provider, 129)

    def test_the_database_refuses_a_canonical_anchor_too(self):
        # Not only the service: identity stays single-homed because the table
        # itself will not hold an anchor, whatever writes to it.
        with self.assertRaises(IntegrityError):
            MovieExternalId.objects.create(movie=self.movie, provider="tmdb", value="129")

    def test_the_database_refuses_one_id_naming_two_films(self):
        other = Movie.objects.create(tmdb_id=130, title="Other")
        MovieExternalId.objects.create(movie=self.movie, provider="mal", value="199")
        with self.assertRaises(IntegrityError):
            MovieExternalId.objects.create(movie=other, provider="mal", value="199")

    def test_a_provider_outside_the_list_does_not_validate(self):
        for provider in ("flixster", "P", "P0", "p2603", "P2603x"):
            external = MovieExternalId(movie=self.movie, provider=provider, value="x")
            with self.subTest(provider=provider), self.assertRaises(ValidationError):
                external.full_clean()

    def test_a_wikidata_property_number_validates(self):
        # Every identifier Wikidata gives a film is kept, under its property's
        # number when this server has no name for the catalogue.
        MovieExternalId(movie=self.movie, provider="P2603", value="4537").full_clean()


class ResolveMovieTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.movie = Movie.objects.create(tmdb_id=372058, imdb_id="tt5311514", title="Your Name.")

    def test_the_anchors_resolve_off_the_row(self):
        self.assertEqual(resolve_movie("tmdb", 372058), self.movie)
        self.assertEqual(resolve_movie("tmdb", "372058"), self.movie)
        self.assertEqual(resolve_movie("imdb", "tt5311514"), self.movie)

    def test_a_secondary_id_resolves_off_the_table(self):
        remember_external_id(self.movie, "anilist", 21519)
        self.assertEqual(resolve_movie("anilist", 21519), self.movie)

    def test_an_unknown_reference_resolves_to_nothing(self):
        self.assertIsNone(resolve_movie("mal", 199))
        self.assertIsNone(resolve_movie("tmdb", 4242))
        self.assertIsNone(resolve_movie("tmdb", "not a number"))
        self.assertIsNone(resolve_movie("", 199))
        self.assertIsNone(resolve_movie("mal", None))


class EnsureMovieRaceTests(TestCase):
    """Two deliveries naming the same film land on one row, not on an error."""

    def test_losing_the_insert_race_returns_the_film_the_winner_filed(self):
        from fedi.utils import _create_or_reread

        winner = Movie.objects.create(tmdb_id=550, title="Fight Club")
        # What the loser was about to insert, arriving after the winner did.
        with transaction.atomic():
            found = _create_or_reread({"tmdb_id": 550, "title": "Fight Club"}, 550)
        self.assertEqual(found, winner)
        self.assertEqual(Movie.objects.filter(tmdb_id=550).count(), 1)

    def test_an_integrity_error_that_is_not_the_race_still_raises(self):
        from fedi.utils import _create_or_reread

        with self.assertRaises(IntegrityError), transaction.atomic():
            _create_or_reread({"tmdb_id": None, "title": None}, None)
