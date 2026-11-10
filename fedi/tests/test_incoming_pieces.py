"""A mark from a catalogue peer arrives in pieces, and is read out of them.

The other half of :mod:`fedi.tests.test_related_pieces`. NeoDB says in
``relatedWith`` what this server says in fields of its own, so a note read only
the MovieBuff way lands here as a work nobody graded, said nothing about and put
on no shelf — and a grade given out of ten used to be thrown away outright for
being off a scale it never claimed to be on.
"""

from django.test import SimpleTestCase, TestCase, override_settings

from fedi.cards import note_action
from fedi.models import FediRemoteActor, FediRemoteReview
from fedi.services.movies import (
    WATCHED,
    WATCHLIST,
    ensure_movie_from_note,
    rating_of,
    review_of,
    upsert_remote_review,
)
from fedi.services.pieces import (
    COMMENT_TYPE,
    RATING_TYPE,
    REVIEW_TYPE,
    STATUS_TYPE,
    WIRE_COMPLETE,
    WIRE_PROGRESS,
    WIRE_WISHLIST,
    mark_in,
)
from fedi.services.tv import upsert_remote_tv_review, watch_state_of
from movies.models import Movie
from tv.models import FediRemoteTvReview, TvSeason, TvShow

PEER_WORK = "https://catalogue.example/movie/aBc123"


def piece(piece_type: str, **fields) -> dict:
    """Return one statement of a mark, as a catalogue peer publishes it."""
    return {
        "id": f"https://catalogue.example/notes/1#{piece_type.lower()}",
        "type": piece_type,
        "withRegardTo": PEER_WORK,
        "published": "2026-08-18T10:00:00+00:00",
        **fields,
    }


class ReadingAMarkTests(SimpleTestCase):
    """What the pieces say, read back into the terms this server stores."""

    def note(self, pieces) -> dict:
        return {"id": "https://catalogue.example/notes/1", "type": "Note", "relatedWith": pieces}

    def test_a_lone_piece_is_read_the_way_a_list_of_them_is(self):
        # Their older posts carry one object where the newer ones carry a list,
        # and a mark read from only one shape is lost for half their history.
        lone = self.note(piece(STATUS_TYPE, status=WIRE_COMPLETE))
        listed = self.note([piece(STATUS_TYPE, status=WIRE_COMPLETE)])

        self.assertEqual(mark_in(lone).status, WIRE_COMPLETE)
        self.assertEqual(mark_in(listed).status, WIRE_COMPLETE)

    def test_a_grade_is_rescaled_from_the_scale_it_declares(self):
        # Eight out of ten, on a scale that starts at one, is four out of five.
        graded = self.note([piece(RATING_TYPE, value=8, best=10, worst=1)])

        self.assertEqual(mark_in(graded).rating, 4.0)

    def test_a_rescaled_grade_lands_on_a_half_star(self):
        # Seventy-three out of a hundred is 3.785 out of five, which is not a
        # grade anybody here could have given.
        graded = self.note([piece(RATING_TYPE, value=73, best=100, worst=0)])

        self.assertEqual(mark_in(graded).rating, 4.0)

    def test_the_bottom_of_a_peers_scale_is_the_bottom_of_ours(self):
        # Both servers grade in ten half stars; only the words for the bottom
        # one differ, theirs being 1 and ours half a star. Reading their floor
        # as a zero put every grade in the bottom half of the scale half a star
        # below what its author gave it: their 5 — two and a half stars on their
        # own page — used to arrive here as two.
        floor = self.note([piece(RATING_TYPE, value=1, best=10, worst=1)])
        middle = self.note([piece(RATING_TYPE, value=5, best=10, worst=1)])

        self.assertEqual(mark_in(floor).rating, 0.5)
        self.assertEqual(mark_in(middle).rating, 2.5)

    def test_a_grade_declaring_no_scale_is_taken_on_ours(self):
        graded = self.note([piece(RATING_TYPE, value=3.5)])

        self.assertEqual(mark_in(graded).rating, 3.5)

    def test_a_grade_off_our_scale_and_declaring_none_is_not_a_grade(self):
        graded = self.note([piece(RATING_TYPE, value=8)])

        self.assertIsNone(mark_in(graded).rating)

    def test_a_standing_nobody_here_reads_is_not_read(self):
        shelved = self.note([piece(STATUS_TYPE, status="abandoned")])

        self.assertEqual(mark_in(shelved).status, "")

    def test_the_comment_is_what_was_said_about_the_work(self):
        said = self.note([piece(COMMENT_TYPE, content="Better than I remembered.")])

        self.assertEqual(mark_in(said).review, "Better than I remembered.")

    def test_a_review_stands_in_when_nothing_was_commented(self):
        # A review travels as markup and is stored as the text it says, because
        # what shows it escapes it and would otherwise show the tags.
        written = self.note([piece(REVIEW_TYPE, content="<p>A whole essay.</p>")])

        self.assertEqual(mark_in(written).review, "A whole essay.")

    def test_the_comment_wins_over_the_review_when_both_travel(self):
        both = self.note(
            [
                piece(REVIEW_TYPE, content="<p>The long version.</p>"),
                piece(COMMENT_TYPE, content="The short one."),
            ]
        )

        self.assertEqual(mark_in(both).review, "The short one.")

    def test_the_pieces_say_which_work_they_regard(self):
        self.assertEqual(mark_in(self.note([piece(STATUS_TYPE)])).work, PEER_WORK)

    def test_a_note_carrying_no_pieces_makes_no_mark(self):
        empty = mark_in({"id": "https://catalogue.example/notes/1", "type": "Note"})

        self.assertEqual(empty, ("", None, "", ""))

    def test_a_grade_read_off_a_piece_is_the_grade_the_note_carries(self):
        graded = self.note([piece(RATING_TYPE, value=9, best=10, worst=1)])

        self.assertEqual(rating_of(graded), 4.5)

    def test_what_the_note_says_outright_is_believed_over_its_pieces(self):
        # A MovieBuff peer says both, and says them on the same scale; reading
        # the field is what every note already federated is read by.
        both = {**self.note([piece(RATING_TYPE, value=1, best=10, worst=1)]), "rating": 4.5}

        said = {**self.note([piece(COMMENT_TYPE, content="in the piece")]), "review": "outright"}

        self.assertEqual(rating_of(both), 4.5)
        self.assertEqual(review_of(said), "outright")


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class IncomingMovieEntryTests(TestCase):
    """A catalogue peer's entry on a film, filed under the film this server holds."""

    @classmethod
    def setUpTestData(cls):
        cls.remote_actor = FediRemoteActor.objects.create(
            id="https://catalogue.example/users/bob", username="bob", host="catalogue.example"
        )
        cls.movie = Movie.objects.create(
            tmdb_id=152601,
            title="Her",
            overview="A lonely writer.",
            release_date="2013-12-18",
            tmdb_poster_path="/her.jpg",
        )
        cls.movie_url = f"https://example.com/movies/details/{cls.movie.id}/"

    def note(self, pieces, **overrides) -> dict:
        note = {
            "id": "https://catalogue.example/notes/1",
            "type": "Note",
            "url": "https://catalogue.example/notes/1",
            "content": "看完了",
            "tag": [{"type": "Movie", "href": self.movie_url, "name": "Her"}],
            "relatedWith": pieces,
        }
        note.update(overrides)
        return note

    def test_a_grade_out_of_ten_is_no_longer_thrown_away(self):
        note = self.note([piece(RATING_TYPE, value=8, best=10, worst=1)])

        filed = upsert_remote_review(self.remote_actor, note, allow_fetch=False)

        self.assertEqual(filed.movie, self.movie)
        self.assertEqual(filed.rating, 4.0)

    def test_the_comment_becomes_the_text_of_the_review(self):
        note = self.note([piece(COMMENT_TYPE, content="Warmer than it had a right to be.")])

        filed = upsert_remote_review(self.remote_actor, note, allow_fetch=False)

        self.assertEqual(filed.review, "Warmer than it had a right to be.")

    def test_an_entry_saying_nothing_but_where_the_film_stands_files_no_review(self):
        # As a watchlist entry from a MovieBuff peer files none: there is
        # nothing to show on the film's page. Where it stands is read elsewhere.
        note = self.note([piece(STATUS_TYPE, status=WIRE_WISHLIST)])

        self.assertIsNone(upsert_remote_review(self.remote_actor, note, allow_fetch=False))
        self.assertFalse(FediRemoteReview.objects.exists())

    def test_where_the_film_stands_puts_it_on_the_same_shelf_a_word_of_ours_would(self):
        watched = self.note([piece(STATUS_TYPE, status=WIRE_COMPLETE)])
        wanted = self.note([piece(STATUS_TYPE, status=WIRE_WISHLIST)])

        self.assertEqual(note_action(watched), WATCHED)
        self.assertEqual(note_action(wanted), WATCHLIST)

    def test_a_note_of_ours_still_says_where_a_film_stands_the_old_way(self):
        self.assertEqual(note_action(self.note([], movieAction=WATCHLIST)), WATCHLIST)

    def test_the_work_is_resolved_from_the_piece_when_the_note_tags_nothing(self):
        note = self.note([piece(STATUS_TYPE, status=WIRE_COMPLETE, withRegardTo=self.movie_url)])
        note.pop("tag")

        self.assertEqual(ensure_movie_from_note(note), self.movie)

    def test_a_note_whose_tag_names_a_show_is_not_resolved_as_a_film(self):
        # Its pieces regard a show, and a show resolved as a film would file a
        # viewing against a film nobody watched.
        show_url = "https://catalogue.example/tv/1"
        note = self.note(
            [piece(STATUS_TYPE, status=WIRE_COMPLETE, withRegardTo=show_url)],
            tag=[{"type": "TVShow", "href": show_url, "name": "Severance"}],
        )

        self.assertIsNone(ensure_movie_from_note(note))


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class IncomingTvEntryTests(TestCase):
    """A catalogue peer's entry on a show, filed under the show this server holds."""

    @classmethod
    def setUpTestData(cls):
        cls.remote_actor = FediRemoteActor.objects.create(
            id="https://catalogue.example/users/bob", username="bob", host="catalogue.example"
        )
        cls.show = TvShow.objects.create(tmdb_id=95396, title="Severance")
        cls.season = TvSeason.objects.create(show=cls.show, season_number=1)

    def note(self, pieces) -> dict:
        return {
            "id": "https://catalogue.example/notes/2",
            "type": "Note",
            "url": "https://catalogue.example/notes/2",
            "content": "看完了",
            "tv": {"type": "show", "tmdb_id": 95396},
            "tag": [{"type": "TVShow", "href": PEER_WORK, "name": "Severance"}],
            "relatedWith": pieces,
        }

    def test_a_standing_said_in_a_piece_is_the_standing_a_field_would_say(self):
        under_way = self.note([piece(STATUS_TYPE, status=WIRE_PROGRESS)])

        self.assertEqual(watch_state_of(under_way), WIRE_PROGRESS)

    def test_a_show_sent_in_pieces_is_filed_under_the_show_we_hold(self):
        note = self.note(
            [
                piece(STATUS_TYPE, status=WIRE_COMPLETE),
                piece(RATING_TYPE, value=10, best=10, worst=1),
                piece(COMMENT_TYPE, content="The severed floor is the whole show."),
            ]
        )

        filed = upsert_remote_tv_review(self.remote_actor, note, allow_fetch=False)

        self.assertEqual(filed.show, self.show)
        self.assertEqual(filed.watch_state, WIRE_COMPLETE)
        self.assertEqual(filed.rating, 5.0)
        self.assertEqual(filed.review, "The severed floor is the whole show.")

    def test_a_show_a_peer_only_shelved_is_kept_for_its_standing_alone(self):
        note = self.note([piece(STATUS_TYPE, status=WIRE_WISHLIST)])

        filed = upsert_remote_tv_review(self.remote_actor, note, allow_fetch=False)

        self.assertEqual(filed.watch_state, WIRE_WISHLIST)
        self.assertEqual(FediRemoteTvReview.objects.count(), 1)
