"""Who wins when two writers pair one catalogue id with two different films.

An id names one thing, so the pairing is exclusive and somebody has to lose.
Before provenance the first writer won for good and nothing could put it right —
not TMDB, not a correspondence table, not a person. These are the cases that say
who wins now, and that a correction stays a correction.
"""

from django.test import TestCase

from moviebuff.catalogues import (
    SOURCE_MANUAL,
    SOURCE_MAPPING,
    SOURCE_PEER,
    SOURCE_TMDB,
)
from movies.models import Movie, MovieExternalId
from movies.selectors import resolve_movie
from movies.services import remember_external_id


class MovieIdProvenanceTests(TestCase):
    def setUp(self):
        self.held = Movie.objects.create(
            tmdb_id=9323, title="Ghost in the Shell", overview="", tmdb_poster_path=""
        )
        self.other = Movie.objects.create(
            tmdb_id=550, title="Fight Club", overview="", tmdb_poster_path=""
        )

    def test_an_unclaimed_id_is_filed_as_it_comes(self):
        external = remember_external_id(self.held, "mal", 43, source=SOURCE_PEER)

        self.assertEqual(external.movie, self.held)
        self.assertEqual(external.source, SOURCE_PEER)

    def test_a_writer_that_says_nothing_gets_the_weakest_standing(self):
        # So a producer that forgets to declare itself cannot pin a pairing down.
        external = remember_external_id(self.held, "mal", 43)

        self.assertEqual(external.source, SOURCE_PEER)

    def test_a_better_placed_source_takes_the_id_over(self):
        remember_external_id(self.other, "mal", 43, source=SOURCE_PEER)

        remember_external_id(self.held, "mal", 43, source=SOURCE_MAPPING)

        self.assertEqual(resolve_movie("mal", "43"), self.held)
        self.assertEqual(MovieExternalId.objects.get().source, SOURCE_MAPPING)

    def test_an_equally_placed_source_does_not(self):
        remember_external_id(self.other, "mal", 43, source=SOURCE_MAPPING)

        remember_external_id(self.held, "mal", 43, source=SOURCE_MAPPING)

        self.assertEqual(resolve_movie("mal", "43"), self.other)

    def test_a_worse_placed_source_does_not(self):
        remember_external_id(self.other, "mal", 43, source=SOURCE_TMDB)

        remember_external_id(self.held, "mal", 43, source=SOURCE_PEER)

        self.assertEqual(resolve_movie("mal", "43"), self.other)
        self.assertEqual(MovieExternalId.objects.get().source, SOURCE_TMDB)

    def test_a_correction_by_hand_is_not_undone_by_the_next_refresh(self):
        remember_external_id(self.held, "mal", 43, source=SOURCE_MANUAL)

        remember_external_id(self.other, "mal", 43, source=SOURCE_TMDB)

        self.assertEqual(resolve_movie("mal", "43"), self.held)

    def test_the_same_pairing_said_better_is_held_on_the_better_word(self):
        # So the next writer to disagree has more to beat than a peer's say-so.
        remember_external_id(self.held, "mal", 43, source=SOURCE_PEER)

        remember_external_id(self.held, "mal", 43, source=SOURCE_MAPPING)

        external = MovieExternalId.objects.get()
        self.assertEqual(external.movie, self.held)
        self.assertEqual(external.source, SOURCE_MAPPING)

    def test_the_same_pairing_said_worse_does_not_lower_it(self):
        remember_external_id(self.held, "mal", 43, source=SOURCE_TMDB)

        remember_external_id(self.held, "mal", 43, source=SOURCE_PEER)

        self.assertEqual(MovieExternalId.objects.get().source, SOURCE_TMDB)

    def test_taking_an_id_over_merges_nothing(self):
        # A source wrong about which film an id names has shown itself wrong, not
        # shown the two films to be one.
        remember_external_id(self.other, "mal", 43, source=SOURCE_PEER)

        remember_external_id(self.held, "mal", 43, source=SOURCE_MAPPING)

        self.assertEqual(Movie.objects.count(), 2)
        self.assertEqual(MovieExternalId.objects.count(), 1)

    def test_a_lesser_source_cannot_give_a_second_number_at_one_catalogue(self):
        # The claim is checked, not only the row it would land on: nothing holds
        # mal:99, so the write would collide with nothing, and it still says
        # something about this film that a better source has already denied.
        remember_external_id(self.held, "mal", 43, source=SOURCE_MAPPING)

        self.assertIsNone(remember_external_id(self.held, "mal", 99, source=SOURCE_PEER))
        self.assertIsNone(resolve_movie("mal", "99"))

    def test_an_equal_source_may_still_add_one(self):
        # A handful of films really do carry two numbers at one catalogue, and
        # the source that knows the first is the one entitled to say so.
        remember_external_id(self.held, "mal", 43, source=SOURCE_MAPPING)

        remember_external_id(self.held, "mal", 99, source=SOURCE_MAPPING)

        self.assertEqual(resolve_movie("mal", "99"), self.held)

    def test_a_different_catalogue_is_not_a_contradiction(self):
        remember_external_id(self.held, "mal", 43, source=SOURCE_MAPPING)

        remember_external_id(self.held, "anidb", 7, source=SOURCE_PEER)

        self.assertEqual(resolve_movie("anidb", "7"), self.held)

    def test_saying_the_same_number_again_is_never_a_contradiction(self):
        remember_external_id(self.held, "mal", 43, source=SOURCE_MAPPING)

        self.assertIsNotNone(
            remember_external_id(self.held, "mal", 43, source=SOURCE_PEER)
        )

    def test_one_film_keeps_the_ids_it_was_not_argued_out_of(self):
        remember_external_id(self.other, "mal", 43, source=SOURCE_PEER)
        remember_external_id(self.other, "anidb", 61, source=SOURCE_PEER)

        remember_external_id(self.held, "mal", 43, source=SOURCE_MAPPING)

        self.assertEqual(resolve_movie("anidb", "61"), self.other)
