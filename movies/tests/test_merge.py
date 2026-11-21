"""What ``merge_movies`` keeps, moves, collapses and adopts.

The only destructive operation in the running code, so it is exercised rather
than trusted: it is meant to run against a live catalogue, where what it drops
cannot be got back.
"""

import datetime
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.utils import timezone

from fedi.models import (
    FediActivity,
    FediRemoteActivity,
    FediRemoteActor,
    FediRemoteList,
    FediRemoteListItem,
    FediRemoteReview,
)
from fedi.services.movies import movie_from_reference
from fedi.services.notes import withdraw_note
from fedi.utils_remote import local_movie, local_movie_url
from movies.merging import merge_movies
from movies.models import (
    Movie,
    MovieAlias,
    MovieExternalId,
    Watched,
    Watchlist,
)
from movies.tests.factories import logged, shelved


def day(month):
    """A viewing date, as the model wants it rather than as a string."""
    return datetime.datetime(2026, month, 1, tzinfo=datetime.UTC)


class MergeMoviesTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        # The case that motivates the whole thing: a film known here only from an
        # anime list, and the same film catalogued from TMDB by another delivery.
        cls.keep = Movie.objects.create(title="Ghost in the Shell")
        cls.drop = Movie.objects.create(tmdb_id=9323, title="Ghost in the Shell")
        cls.ana = User.objects.create(username="ana")

    def peer(self):
        return FediRemoteActor.objects.create(
            id="https://peer.example/users/bo", username="bo", host="peer.example"
        )

    def test_the_survivor_takes_on_the_tmdb_id_it_lacked(self):
        merge_movies(keep=self.keep, drop=self.drop)

        self.keep.refresh_from_db()
        self.assertEqual(self.keep.tmdb_id, 9323)
        self.assertEqual(Movie.objects.count(), 1)

    def test_an_id_the_survivor_already_had_is_not_overwritten(self):
        self.keep.tmdb_id = 550
        self.keep.save(update_fields=["tmdb_id"])

        merge_movies(keep=self.keep, drop=self.drop)

        self.keep.refresh_from_db()
        self.assertEqual(self.keep.tmdb_id, 550)

    def test_the_imdb_id_is_adopted_on_the_same_terms(self):
        self.drop.imdb_id = "tt0113568"
        self.drop.save(update_fields=["imdb_id"])

        merge_movies(keep=self.keep, drop=self.drop)

        self.keep.refresh_from_db()
        self.assertEqual(self.keep.imdb_id, "tt0113568")

    def test_everything_filed_against_the_merged_film_comes_across(self):
        peer = self.peer()
        Watched.objects.create(user=self.ana, movie=self.drop, watched_date=day(1))
        Watchlist.objects.create(user=self.ana, movie=self.drop)
        MovieAlias.objects.create(movie=self.drop, url="https://peer.example/movies/9")
        MovieExternalId.objects.create(movie=self.drop, provider="mal", value="43")
        FediRemoteReview.objects.create(
            ap_id="https://peer.example/notes/1", remote_actor=peer, movie=self.drop
        )
        activity = FediRemoteActivity.objects.create(
            remote_actor=peer,
            ap_id="https://peer.example/activities/1",
            type="Create",
            payload={"object": {}},
        )
        FediRemoteActivity.objects.filter(pk=activity.pk).update(movie=self.drop)

        merge_movies(keep=self.keep, drop=self.drop)

        self.assertEqual(Watched.objects.get().movie, self.keep)
        self.assertEqual(Watchlist.objects.get().movie, self.keep)
        self.assertEqual(MovieExternalId.objects.get().movie, self.keep)
        self.assertEqual(FediRemoteReview.objects.get().movie, self.keep)
        self.assertEqual(FediRemoteActivity.objects.get().movie, self.keep)
        self.assertEqual(
            MovieAlias.objects.get(url="https://peer.example/movies/9").movie, self.keep
        )

    def test_a_merge_moves_a_peers_list_item_onto_the_film_kept(self):
        listed = FediRemoteList.objects.create(
            remote_actor=self.peer(),
            note_id="https://peer.example/notes/2",
            list_id="https://peer.example/lists/1",
            href="https://peer.example/lists/1",
            published=timezone.now(),
            updated=timezone.now(),
        )
        FediRemoteListItem.objects.create(
            list=listed, position=0, work_url="https://peer.example/movies/9", movie=self.drop
        )

        merge_movies(keep=self.keep, drop=self.drop)

        self.assertEqual(FediRemoteListItem.objects.get().movie, self.keep)

    def test_two_viewings_of_the_merged_film_both_survive(self):
        # A rewatch is another row, and a merge must not decide that one of the
        # viewings never happened.
        Watched.objects.create(user=self.ana, movie=self.keep, watched_date=day(1))
        Watched.objects.create(user=self.ana, movie=self.drop, watched_date=day(2))

        merge_movies(keep=self.keep, drop=self.drop)

        self.assertEqual(Watched.objects.filter(movie=self.keep).count(), 2)

    def test_a_film_on_both_rows_is_left_on_the_watchlist_once(self):
        Watchlist.objects.create(user=self.ana, movie=self.keep)
        Watchlist.objects.create(user=self.ana, movie=self.drop)

        merge_movies(keep=self.keep, drop=self.drop)

        self.assertEqual(Watchlist.objects.filter(user=self.ana).count(), 1)

    def test_a_film_still_on_the_watchlist_stays_on_it_through_a_merge(self):
        Watchlist.objects.create(user=self.ana, movie=self.keep, removed_at=timezone.now())
        Watchlist.objects.create(user=self.ana, movie=self.drop)

        merge_movies(keep=self.keep, drop=self.drop)

        self.assertEqual(Watchlist.objects.live().filter(user=self.ana, movie=self.keep).count(), 1)

    def test_two_members_keep_their_own_watchlist_row(self):
        bo = User.objects.create(username="bo")
        Watchlist.objects.create(user=self.ana, movie=self.keep)
        Watchlist.objects.create(user=bo, movie=self.drop)

        merge_movies(keep=self.keep, drop=self.drop)

        self.assertEqual(Watchlist.objects.count(), 2)

    def test_the_merged_film_keeps_answering_at_its_old_address(self):
        old_url = local_movie_url(self.drop.pk)
        old_id = self.drop.pk

        merge_movies(keep=self.keep, drop=self.drop)

        # Both ways a peer can reach it: by our own address, and as the reference
        # a note carries.
        self.assertEqual(local_movie(old_id), self.keep)
        self.assertEqual(movie_from_reference(old_url, allow_fetch=False), self.keep)

    def test_a_peer_s_entry_stored_again_after_a_merge_keeps_its_film(self):
        # ``FediRemoteActivity.save`` re-reads the payload every time, so an edit
        # arriving after a merge must not leave the entry without a title.
        peer = self.peer()
        old_url = local_movie_url(self.drop.pk)
        activity = FediRemoteActivity.objects.create(
            remote_actor=peer,
            ap_id="https://peer.example/activities/1",
            type="Create",
            payload={"object": {"url": old_url}},
        )
        self.assertEqual(activity.movie, self.drop)

        merge_movies(keep=self.keep, drop=self.drop)
        activity.save()

        activity.refresh_from_db()
        self.assertEqual(activity.movie, self.keep)

    def test_merging_a_film_into_itself_changes_nothing(self):
        Watched.objects.create(user=self.ana, movie=self.keep, watched_date=day(1))

        merge_movies(keep=self.keep, drop=self.keep)

        self.assertEqual(Movie.objects.count(), 2)
        self.assertEqual(Watched.objects.count(), 1)

    def test_external_ids_from_both_rows_end_up_on_the_survivor(self):
        MovieExternalId.objects.create(movie=self.keep, provider="mal", value="43")
        MovieExternalId.objects.create(movie=self.drop, provider="anidb", value="43")

        merge_movies(keep=self.keep, drop=self.drop)

        self.assertEqual(
            sorted(MovieExternalId.objects.values_list("provider", flat=True)),
            ["anidb", "mal"],
        )
        self.assertTrue(all(e.movie == self.keep for e in MovieExternalId.objects.all()))


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class MergedPostsTests(TestCase):
    """What a member posted about the merged film is rewritten to name the film kept."""

    @classmethod
    def setUpTestData(cls):
        cls.keep = Movie.objects.create(title="Ghost in the Shell")
        cls.drop = Movie.objects.create(tmdb_id=9323, title="Ghost in the Shell")
        cls.ana = User.objects.create_user("ana", password="pass-for-tests")

    def merged(self):
        with (
            patch("fedi.services.entry_notes.enqueue_fanout") as fanout,
            patch("fedi.services.notes.enqueue_fanout") as withdrawn,
            self.captureOnCommitCallbacks(execute=True),
        ):
            merge_movies(keep=self.keep, drop=self.drop)
        fanout.assert_not_called()
        withdrawn.assert_not_called()

    def test_a_viewings_post_names_the_film_kept_at_its_own_address_unsent(self):
        entry = logged(user=self.ana, movie=self.drop, watched_date=day(1), rating=4.0)
        note_id = entry.ap_object_id

        self.merged()

        activity = FediActivity.objects.get(pk=entry.activity_id)
        self.assertEqual(activity.type, "Update")
        self.assertEqual(activity.payload["object"]["id"], note_id)
        self.assertIn(f"/movies/details/{self.keep.pk}/", str(activity.payload["object"]))
        self.assertNotIn(f"/movies/details/{self.drop.pk}/", str(activity.payload["object"]))

    def test_a_watchlist_post_names_the_film_kept_unsent(self):
        entry = shelved(user=self.ana, movie=self.drop)

        self.merged()

        activity = FediActivity.objects.get(object_id=entry.ap_object_id)
        self.assertEqual(activity.type, "Update")
        self.assertEqual(activity.payload["object"]["id"], entry.ap_object_id)
        self.assertIn(f"/movies/details/{self.keep.pk}/", activity.payload["object"]["content"])

    def test_two_grades_become_one_the_latest_on_the_first_viewing(self):
        first = logged(user=self.ana, movie=self.keep, watched_date=day(1), rating=2.0)
        later = logged(
            user=self.ana, movie=self.drop, watched_date=day(3), rating=5.0, review="Better."
        )

        self.merged()

        first.refresh_from_db()
        later.refresh_from_db()
        self.assertEqual((first.rating, first.review), (5.0, "Better."))
        self.assertEqual((later.rating, later.review), (None, ""))

    def test_a_viewing_taken_back_moves_with_its_post_still_standing(self):
        entry = logged(user=self.ana, movie=self.drop, watched_date=day(1))
        Watched.all_viewings.filter(pk=entry.pk).update(removed_at=timezone.now())

        self.merged()

        entry.refresh_from_db()
        self.assertEqual(entry.movie, self.keep)
        activity = FediActivity.objects.get(pk=entry.activity_id)
        self.assertIn(f"/movies/details/{self.keep.pk}/", str(activity.payload["object"]))

    def test_a_post_taken_down_or_never_written_stays_as_it_is(self):
        gone = logged(user=self.ana, movie=self.drop, watched_date=day(1))
        withdraw_note(self.ana, gone.activity, gone.ap_object_id)
        Watched.objects.create(user=self.ana, movie=self.drop, watched_date=day(2))
        notes = FediActivity.objects.count()

        self.merged()

        self.assertEqual(FediActivity.objects.count(), notes)
        self.assertEqual(FediActivity.objects.get(pk=gone.activity_id).type, "Delete")
