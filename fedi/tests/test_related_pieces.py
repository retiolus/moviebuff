"""An entry travels broken into pieces, so a catalogue can file what was done.

A note has always named the work in ``tag``; the entry itself travels beside
it in ``relatedWith``. Without the second, a catalogue reading one of our notes
records the film and drops everything the member said about it.

The same three statements for a film and for a show, built in one place — the
two sides drifted apart once by each spelling for itself what they were both
saying.
"""

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from fedi.models import FediActivity
from fedi.services.movies import ACTION_FIELD, WATCHED, WATCHLIST
from fedi.services.pieces import (
    CATALOGUE_TYPES,
    COMMENT_TYPE,
    RATING_BEST,
    RATING_TYPE,
    RATING_WORST,
    STATUS_TYPE,
    WIRE_COMPLETE,
    WIRE_WISHLIST,
    related_pieces,
)
from movies.models import Movie, Watched, Watchlist
from tv.models import TvEpisode, TvProgress, TvSeason, TvShow, TvWatch, TvWatchlist


def piece_types(note: dict) -> list[str]:
    """Return the kind of each statement a note's entry is broken into."""
    return [piece["type"] for piece in note.get("relatedWith", [])]


def piece_of(note: dict, piece_type: str) -> dict:
    """Return the one statement of that kind a note carries."""
    return next(piece for piece in note["relatedWith"] if piece["type"] == piece_type)


class PublishingTestCase(TestCase):
    """A member whose entries leave this server, and the last note they raised."""

    def setUp(self):
        cache.clear()
        self.user = get_user_model().objects.create_user(username="alice", password="pwd")
        profile = self.user.userprofile
        profile.fedi_enabled = True
        profile.save()

    def last_note(self) -> dict:
        return FediActivity.objects.order_by("-id").first().payload["object"]


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class MovieEntryPiecesTests(PublishingTestCase):
    def setUp(self):
        super().setUp()
        self.movie = Movie.objects.create(
            tmdb_id=152601,
            title="Her",
            overview="A lonely writer.",
            release_date="2013-12-18",
            tmdb_poster_path="/her.jpg",
        )

    def test_a_viewing_graded_and_written_up_makes_three_statements(self):
        Watched.objects.create(
            user=self.user,
            movie=self.movie,
            watched_date=timezone.now(),
            rating=3.5,
            review="Warmer than it had any right to be.",
        )

        self.assertEqual(piece_types(self.last_note()), [STATUS_TYPE, RATING_TYPE, COMMENT_TYPE])

    def test_a_viewing_nobody_graded_says_only_where_the_film_stands(self):
        Watched.objects.create(user=self.user, movie=self.movie, watched_date=timezone.now())

        self.assertEqual(piece_types(self.last_note()), [STATUS_TYPE])

    def test_a_watchlist_entry_makes_one(self):
        Watchlist.objects.create(user=self.user, movie=self.movie)
        note = self.last_note()

        self.assertEqual(piece_types(note), [STATUS_TYPE])
        self.assertEqual(piece_of(note, STATUS_TYPE)["status"], WIRE_WISHLIST)

    def test_a_film_now_stands_where_a_show_would_stand(self):
        # The whole of F7: one gesture, one word for it. What the film side has
        # always said in ``movieAction`` stays put, because every MovieBuff peer
        # already reads it — the shelf word is an addition beside it, not a
        # replacement for it.
        Watched.objects.create(user=self.user, movie=self.movie, watched_date=timezone.now())
        note = self.last_note()

        self.assertEqual(piece_of(note, STATUS_TYPE)["status"], WIRE_COMPLETE)
        self.assertEqual(note[ACTION_FIELD], WATCHED)

    def test_the_older_vocabulary_is_left_exactly_as_it_was(self):
        Watchlist.objects.create(user=self.user, movie=self.movie)

        self.assertEqual(self.last_note()[ACTION_FIELD], WATCHLIST)

    def test_a_grade_declares_the_scale_it_was_given_on(self):
        # A reader rescales from the bounds the piece declares and assumes its
        # own when they are absent, which is how 3.5 out of 5 arrives as
        # something nobody meant.
        Watched.objects.create(
            user=self.user, movie=self.movie, watched_date=timezone.now(), rating=3.5
        )
        rating = piece_of(self.last_note(), RATING_TYPE)

        self.assertEqual(rating["value"], 3.5)
        self.assertEqual(rating["best"], RATING_BEST)
        self.assertEqual(rating["worst"], RATING_WORST)

    def test_every_piece_regards_the_work_the_tag_names(self):
        Watched.objects.create(
            user=self.user,
            movie=self.movie,
            watched_date=timezone.now(),
            rating=4.0,
            review="Still thinking about it.",
        )
        note = self.last_note()
        work = note["tag"][0]["href"]

        self.assertTrue(work)
        for piece in note["relatedWith"]:
            self.assertEqual(piece["withRegardTo"], work)
            self.assertEqual(piece["attributedTo"], note["attributedTo"])
            self.assertEqual(piece["href"], note["id"])

    def test_a_piece_carries_the_times_a_reader_reaches_for_without_checking(self):
        watched = Watched.objects.create(
            user=self.user, movie=self.movie, watched_date=timezone.now(), rating=2.0
        )
        for piece in self.last_note()["relatedWith"]:
            self.assertEqual(piece["published"], self.last_note()["published"])
            self.assertNotIn("updated", piece)

        watched.rating = 4.5
        watched.save()
        note = self.last_note()

        for piece in note["relatedWith"]:
            self.assertEqual(piece["updated"], note["updated"])
            self.assertEqual(piece["published"], note["published"])

    def test_a_rewritten_viewing_says_the_grade_it_now_carries(self):
        watched = Watched.objects.create(
            user=self.user, movie=self.movie, watched_date=timezone.now(), rating=2.0
        )
        watched.rating = 4.5
        watched.review = "Second time was kinder."
        watched.save()
        note = self.last_note()

        self.assertEqual(piece_of(note, RATING_TYPE)["value"], 4.5)
        self.assertEqual(piece_of(note, COMMENT_TYPE)["content"], "Second time was kinder.")

    def test_each_piece_is_named_apart_from_its_neighbours(self):
        Watched.objects.create(
            user=self.user,
            movie=self.movie,
            watched_date=timezone.now(),
            rating=3.0,
            review="Good.",
        )
        ids = [piece["id"] for piece in self.last_note()["relatedWith"]]

        self.assertEqual(len(set(ids)), 3)


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class TvEntryPiecesTests(PublishingTestCase):
    def setUp(self):
        super().setUp()
        self.show = TvShow.objects.create(
            tmdb_id=95396, title="Severance", tmdb_poster_path="/sev.jpg"
        )
        self.season = TvSeason.objects.create(show=self.show, season_number=1)

    def test_a_viewing_graded_and_written_up_makes_three_statements(self):
        TvWatch.objects.create(
            user=self.user,
            season=self.season,
            watched_date=timezone.now(),
            rating=5.0,
            review="The severed floor is the whole show.",
        )

        self.assertEqual(piece_types(self.last_note()), [STATUS_TYPE, RATING_TYPE, COMMENT_TYPE])

    def test_a_show_meant_to_be_watched_makes_one(self):
        # An intention now has a table of its own, and the wire word did not move
        # with it: what leaves this server for a show on the list is the same
        # ``wishlist`` a film's watchlist entry has always sent.
        TvWatchlist.objects.create(user=self.user, show=self.show)
        note = self.last_note()

        self.assertEqual(piece_types(note), [STATUS_TYPE])
        self.assertEqual(piece_of(note, STATUS_TYPE)["status"], WIRE_WISHLIST)

    def test_a_show_under_way_says_so(self):
        # The fact axis, read off the other table; a standing a member sets by
        # hand still says ``progress`` on the wire.
        TvProgress.objects.create(user=self.user, show=self.show, state=TvProgress.WATCHING)

        self.assertEqual(piece_of(self.last_note(), STATUS_TYPE)["status"], "progress")

    def test_a_grade_declares_the_same_scale_a_film_declares(self):
        TvWatch.objects.create(
            user=self.user, show=self.show, watched_date=timezone.now(), rating=4.5
        )
        rating = piece_of(self.last_note(), RATING_TYPE)

        self.assertEqual(rating["best"], RATING_BEST)
        self.assertEqual(rating["worst"], RATING_WORST)

    def test_every_piece_regards_the_subject_the_tag_names(self):
        TvWatch.objects.create(
            user=self.user, season=self.season, watched_date=timezone.now(), rating=3.0
        )
        note = self.last_note()

        for piece in note["relatedWith"]:
            self.assertEqual(piece["withRegardTo"], note["tag"][0]["href"])


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class OneWorkPerNoteTests(PublishingTestCase):
    """A note names one catalogue entry, because a second makes it unreadable.

    A reader takes the single work out of ``tag``; finding two it cannot tell
    which the entry is about, and drops the post whole rather than guess. Every
    note this server raises is checked here, at all four levels.
    """

    def setUp(self):
        super().setUp()
        self.movie = Movie.objects.create(
            tmdb_id=152601, title="Her", release_date="2013-12-18", tmdb_poster_path="/her.jpg"
        )
        self.show = TvShow.objects.create(
            tmdb_id=95396, title="Severance", tmdb_poster_path="/sev.jpg"
        )
        self.season = TvSeason.objects.create(show=self.show, season_number=1)
        self.episode = TvEpisode.objects.create(
            season=self.season, episode_number=1, name="Good News About Hell"
        )

    def assertNamesOneWork(self, note):
        catalogue = [tag for tag in note.get("tag", []) if tag.get("type") in CATALOGUE_TYPES]
        self.assertEqual(len(catalogue), 1)

    def test_a_viewing_names_one_film(self):
        Watched.objects.create(user=self.user, movie=self.movie, watched_date=timezone.now())
        self.assertNamesOneWork(self.last_note())

    def test_a_watchlist_entry_names_one_film(self):
        Watchlist.objects.create(user=self.user, movie=self.movie)
        self.assertNamesOneWork(self.last_note())

    def test_a_show_on_the_watchlist_names_the_show_and_nothing_under_it(self):
        TvWatchlist.objects.create(user=self.user, show=self.show)
        self.assertNamesOneWork(self.last_note())

    def test_a_viewing_of_a_season_names_the_season_and_not_its_show(self):
        TvWatch.objects.create(user=self.user, season=self.season, watched_date=timezone.now())
        self.assertNamesOneWork(self.last_note())

    def test_a_viewing_of_an_episode_names_the_episode_and_not_its_parents(self):
        TvWatch.objects.create(user=self.user, episode=self.episode, watched_date=timezone.now())
        self.assertNamesOneWork(self.last_note())


class PiecesWithoutAWorkTests(SimpleTestCase):
    """What the builder refuses, read off a note and nothing else."""

    def note(self, **overrides) -> dict:
        note = {
            "id": "https://example.com/notes/1",
            "type": "Note",
            "attributedTo": "https://example.com/users/alice",
            "published": "2026-08-18T10:00:00+00:00",
            "tag": [{"type": "Movie", "href": "https://example.com/movies/details/1/"}],
        }
        note.update(overrides)
        return note

    def test_a_note_naming_no_work_carries_nothing(self):
        # A peer drops such a post before it looks for an entry at all.
        self.assertEqual(related_pieces(self.note(tag=[]), WIRE_COMPLETE), [])

    def test_a_tag_that_names_no_catalogue_entry_is_not_one(self):
        mention = [{"type": "Mention", "href": "https://peer.example/users/bob"}]

        self.assertEqual(related_pieces(self.note(tag=mention), WIRE_COMPLETE), [])

    def test_a_standing_nobody_could_read_carries_nothing(self):
        self.assertEqual(related_pieces(self.note(), "abandoned"), [])

    def test_an_empty_review_is_not_a_comment(self):
        pieces = related_pieces(self.note(review="   "), WIRE_COMPLETE)

        self.assertEqual([piece["type"] for piece in pieces], [STATUS_TYPE])

    def test_a_grade_of_zero_is_still_a_grade_that_was_given(self):
        pieces = related_pieces(self.note(rating=0), WIRE_COMPLETE)

        self.assertEqual([piece["type"] for piece in pieces], [STATUS_TYPE, RATING_TYPE])
