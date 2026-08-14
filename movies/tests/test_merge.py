"""What ``merge_movies`` keeps, moves, collapses and adopts.

The only destructive operation in the running code, so it is exercised rather
than trusted: it is meant to run against a live catalogue, where what it drops
cannot be got back.
"""

import datetime

from django.contrib.auth.models import User
from django.test import TestCase

from fedi.models import FediRemoteActivity, FediRemoteActor, FediRemoteReview
from fedi.services.movies import _movie_from_reference
from fedi.utils_remote import local_movie, local_movie_url
from movies.models import (
    CustomWatchlist,
    CustomWatchlistItem,
    Movie,
    MovieAlias,
    MovieExternalId,
    Watched,
    Watchlist,
)
from movies.services import merge_movies


def day(month):
    """A viewing date, as the model wants it rather than as a string."""
    return datetime.datetime(2026, month, 1, tzinfo=datetime.UTC)


class MergeMoviesTests(TestCase):
    def setUp(self):
        # The case that motivates the whole thing: a film known here only from an
        # anime list, and the same film catalogued from TMDB by another delivery.
        self.keep = Movie.objects.create(title="Ghost in the Shell")
        self.drop = Movie.objects.create(tmdb_id=9323, title="Ghost in the Shell")
        self.ana = User.objects.create(username="ana")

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

    def test_every_mark_filed_against_the_merged_film_comes_across(self):
        peer = self.peer()
        Watched.objects.create(
            user=self.ana, movie=self.drop, watched_date=day(1)
        )
        Watchlist.objects.create(user=self.ana, movie=self.drop)
        custom = CustomWatchlist.objects.create(name="Anime", created_by=self.ana)
        CustomWatchlistItem.objects.create(
            watchlist=custom, movie=self.drop, added_by=self.ana
        )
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
        self.assertEqual(CustomWatchlistItem.objects.get().movie, self.keep)
        self.assertEqual(MovieExternalId.objects.get().movie, self.keep)
        self.assertEqual(FediRemoteReview.objects.get().movie, self.keep)
        self.assertEqual(FediRemoteActivity.objects.get().movie, self.keep)
        self.assertEqual(
            MovieAlias.objects.get(url="https://peer.example/movies/9").movie, self.keep
        )

    def test_two_viewings_of_the_merged_film_both_survive(self):
        # A rewatch is another row, and a merge must not decide that one of the
        # viewings never happened.
        Watched.objects.create(
            user=self.ana, movie=self.keep, watched_date=day(1)
        )
        Watched.objects.create(
            user=self.ana, movie=self.drop, watched_date=day(2)
        )

        merge_movies(keep=self.keep, drop=self.drop)

        self.assertEqual(Watched.objects.filter(movie=self.keep).count(), 2)

    def test_a_film_on_both_rows_is_left_on_the_watchlist_once(self):
        Watchlist.objects.create(user=self.ana, movie=self.keep)
        Watchlist.objects.create(user=self.ana, movie=self.drop)

        merge_movies(keep=self.keep, drop=self.drop)

        self.assertEqual(Watchlist.objects.filter(user=self.ana).count(), 1)

    def test_two_members_keep_their_own_watchlist_row(self):
        bo = User.objects.create(username="bo")
        Watchlist.objects.create(user=self.ana, movie=self.keep)
        Watchlist.objects.create(user=bo, movie=self.drop)

        merge_movies(keep=self.keep, drop=self.drop)

        self.assertEqual(Watchlist.objects.count(), 2)

    def test_a_film_on_both_rows_is_left_on_a_custom_list_once(self):
        custom = CustomWatchlist.objects.create(name="Anime", created_by=self.ana)
        for movie in (self.keep, self.drop):
            CustomWatchlistItem.objects.create(
                watchlist=custom, movie=movie, added_by=self.ana
            )

        merge_movies(keep=self.keep, drop=self.drop)

        self.assertEqual(CustomWatchlistItem.objects.count(), 1)

    def test_two_custom_lists_each_keep_their_entry(self):
        first = CustomWatchlist.objects.create(name="Anime", created_by=self.ana)
        second = CustomWatchlist.objects.create(name="Rewatch", created_by=self.ana)
        CustomWatchlistItem.objects.create(
            watchlist=first, movie=self.keep, added_by=self.ana
        )
        CustomWatchlistItem.objects.create(
            watchlist=second, movie=self.drop, added_by=self.ana
        )

        merge_movies(keep=self.keep, drop=self.drop)

        self.assertEqual(CustomWatchlistItem.objects.count(), 2)

    def test_the_merged_film_keeps_answering_at_its_old_address(self):
        old_url = local_movie_url(self.drop.pk)
        old_id = self.drop.pk

        merge_movies(keep=self.keep, drop=self.drop)

        # Both ways a peer can reach it: by our own address, and as the reference
        # a note carries.
        self.assertEqual(local_movie(old_id), self.keep)
        self.assertEqual(
            _movie_from_reference(old_url, allow_fetch=False), self.keep
        )

    def test_a_mark_stored_again_after_a_merge_keeps_its_film(self):
        # ``FediRemoteActivity.save`` re-reads the payload every time, so an edit
        # arriving after a merge must not leave the mark without a title.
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
        Watched.objects.create(
            user=self.ana, movie=self.keep, watched_date=day(1)
        )

        merge_movies(keep=self.keep, drop=self.keep)

        self.assertEqual(Movie.objects.count(), 2)
        self.assertEqual(Watched.objects.count(), 1)

    def test_external_ids_from_both_rows_end_up_on_the_survivor(self):
        MovieExternalId.objects.create(movie=self.keep, provider="mal", value="43")
        MovieExternalId.objects.create(movie=self.drop, provider="anidb", value="43")

        merge_movies(keep=self.keep, drop=self.drop)

        self.assertEqual(
            sorted(
                MovieExternalId.objects.values_list("provider", flat=True)
            ),
            ["anidb", "mal"],
        )
        self.assertTrue(
            all(e.movie == self.keep for e in MovieExternalId.objects.all())
        )
