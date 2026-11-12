"""What the accounts a reader follows have made of a title, read off one page."""

import datetime

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from fedi.circle import circle_on, circle_rating
from fedi.models import (
    FediFollower,
    FediFollowing,
    FediRemoteActivity,
    FediRemoteActor,
    FediRemoteReview,
)
from fedi.services.blocks import mute
from fedi.utils_actor import ensure_activitypub_identity
from movies.models import Watched, Watchlist
from movies.tests.test_logging import complete_movie
from tv.models import (
    FediRemoteTvReview,
    TvEpisode,
    TvProgress,
    TvSeason,
    TvShow,
    TvWatch,
    TvWatchlist,
)


@override_settings(ACTIVITYPUB_ENABLED=True)
class CircleTestCase(TestCase):
    """The reader, the people they follow, and a way to make each kind of entry."""

    def setUp(self):
        self.reader = self._member("alice")
        self.actor = self.reader.fediactor
        self.counter = 0

    def _member(self, username):
        user = get_user_model().objects.create_user(username, password="pwd")
        ensure_activitypub_identity(user, expose=True)
        return user

    def follow(self, user, *, mutual=False):
        """Make the reader follow one of this server's members."""
        actor_id = user.fediactor.actor_id
        FediFollowing.objects.create(
            actor=self.actor, remote_actor_id=actor_id, state=FediFollowing.ACCEPTED
        )
        if mutual:
            FediFollower.objects.create(
                actor=self.actor,
                remote_actor_id=actor_id,
                inbox=user.fediactor.inbox_url,
                state=FediFollower.ACCEPTED,
            )
        return user

    def peer(self, username, *, followed=True, mutual=False):
        """Make an account on another server, followed by the reader by default."""
        actor_id = f"https://peer.example/users/{username}"
        remote = FediRemoteActor.objects.create(
            id=actor_id,
            username=username,
            display_name=username.title(),
            host="peer.example",
            is_moviebuff=True,
        )
        if followed:
            FediFollowing.objects.create(
                actor=self.actor, remote_actor_id=actor_id, state=FediFollowing.ACCEPTED
            )
        if mutual:
            FediFollower.objects.create(
                actor=self.actor,
                remote_actor_id=actor_id,
                inbox=f"{actor_id}/inbox",
                state=FediFollower.ACCEPTED,
            )
        return remote

    def entry(self, remote, obj):
        """Store one of a peer's entries the way the inbox would have."""
        self.counter += 1
        ap_id = f"{remote.id}/act/{self.counter}"
        return FediRemoteActivity.objects.create(
            remote_actor=remote,
            ap_id=ap_id,
            type="Create",
            payload={
                "id": ap_id,
                "type": "Create",
                "object": {
                    "id": f"{remote.id}/note/{self.counter}",
                    "type": "Note",
                    **obj,
                },
            },
        )

    def states(self, subject):
        return {row["handle"]: row["state"] for row in circle_on(subject, self.reader)}


class AFilmSaysWhoYouFollowHasSeenItTests(CircleTestCase):
    def setUp(self):
        super().setUp()
        self.movie = complete_movie()

    def test_an_account_nobody_follows_is_not_on_the_block(self):
        stranger = self._member("stranger")
        Watched.objects.create(
            user=stranger, movie=self.movie, watched_date=timezone.now(), rating=5.0
        )

        self.assertEqual(circle_on(self.movie, self.reader), [])

    def test_a_member_the_reader_follows_is(self):
        bob = self.follow(self._member("bob"))
        Watched.objects.create(user=bob, movie=self.movie, watched_date=timezone.now(), rating=4.0)

        (row,) = circle_on(self.movie, self.reader)

        self.assertEqual(row["handle"], "@bob")
        self.assertEqual(row["state"], "watched")
        self.assertEqual(row["rating"], 4.0)
        self.assertTrue(row["is_local"])

    def test_a_film_only_meant_to_be_watched_says_so(self):
        bob = self.follow(self._member("bob"))
        Watchlist.objects.create(user=bob, movie=self.movie)

        self.assertEqual(self.states(self.movie), {"@bob": "watchlist"})

    def test_a_film_taken_off_a_list_is_no_longer_on_it(self):
        bob = self.follow(self._member("bob"))
        Watchlist.objects.create(user=bob, movie=self.movie, removed_at=timezone.now())

        self.assertEqual(circle_on(self.movie, self.reader), [])

    def test_watching_it_outranks_meaning_to(self):
        bob = self.follow(self._member("bob"))
        Watchlist.objects.create(user=bob, movie=self.movie)
        Watched.objects.create(user=bob, movie=self.movie, watched_date=timezone.now())

        self.assertEqual(self.states(self.movie), {"@bob": "watched"})

    def test_a_rewatch_without_a_grade_keeps_the_grade_that_was_given(self):
        # The rule the film's own panel already follows: logging a second
        # viewing and saying nothing about it does not unsay the first.
        bob = self.follow(self._member("bob"))
        older = timezone.now() - datetime.timedelta(days=30)
        Watched.objects.create(user=bob, movie=self.movie, watched_date=older, rating=5.0)
        Watched.objects.create(user=bob, movie=self.movie, watched_date=timezone.now())

        (row,) = circle_on(self.movie, self.reader)

        self.assertEqual(row["rating"], 5.0)

    def test_a_peers_last_entry_is_where_the_film_stands(self):
        # Wished for, then watched: it has left the watchlist. What settles the
        # order is the moment each entry names, not the order they arrived in.
        carol = self.peer("carol")
        self.entry(
            carol,
            {
                "movieAction": "watchlist",
                "movie": {"tmdb_id": self.movie.tmdb_id},
                "published": "2026-01-01T10:00:00Z",
            },
        )
        self.entry(
            carol,
            {
                "movieAction": "watched",
                "movie": {"tmdb_id": self.movie.tmdb_id},
                "published": "2026-02-01T10:00:00Z",
            },
        )

        self.assertEqual(self.states(self.movie), {"@carol@peer.example": "watched"})

    def test_a_peers_review_reaches_the_block_with_their_words(self):
        carol = self.peer("carol")
        FediRemoteReview.objects.create(
            audience="public",
            ap_id="https://peer.example/notes/9",
            remote_actor=carol,
            movie=self.movie,
            rating=3.5,
            review="Not for me.",
            url="https://peer.example/notes/9",
        )

        (row,) = circle_on(self.movie, self.reader)

        self.assertEqual(row["state"], "watched")
        self.assertEqual(row["review"], "Not for me.")
        self.assertEqual(row["rating"], 3.5)
        self.assertEqual(row["permalink"], "https://peer.example/notes/9")

    def test_a_mutual_follow_leads_whatever_the_others_did(self):
        # A one-way follow that watched it, and a mutual one that only means to:
        # the mutual leads, because the block is sorted by who before by what.
        watcher = self.follow(self._member("watcher"))
        Watched.objects.create(user=watcher, movie=self.movie, watched_date=timezone.now())
        friend = self.follow(self._member("friend"), mutual=True)
        Watchlist.objects.create(user=friend, movie=self.movie)

        self.assertEqual(
            [row["handle"] for row in circle_on(self.movie, self.reader)], ["@friend", "@watcher"]
        )

    def test_an_account_the_reader_muted_is_not_on_the_block(self):
        bob = self.follow(self._member("bob"))
        Watched.objects.create(user=bob, movie=self.movie, watched_date=timezone.now(), rating=1.0)

        mute(self.actor, bob.fediactor.actor_id)

        self.assertEqual(circle_on(self.movie, self.reader), [])

    def test_a_reader_following_nobody_is_told_nothing(self):
        bob = self._member("bob")
        Watched.objects.create(user=bob, movie=self.movie, watched_date=timezone.now())

        self.assertEqual(circle_on(self.movie, self.reader), [])

    def test_a_visitor_who_is_not_signed_in_is_told_nothing(self):
        class Anonymous:
            is_authenticated = False

        self.assertEqual(circle_on(self.movie, Anonymous()), [])
        self.assertEqual(circle_on(self.movie, None), [])

    def test_a_member_who_never_minted_an_identity_is_told_nothing(self):
        with override_settings(ACTIVITYPUB_ENABLED=False):
            nobody = get_user_model().objects.create_user("nobody", password="pwd")

        self.assertEqual(circle_on(self.movie, nobody), [])


class ASeriesSaysWhereTheyHaveGotToTests(CircleTestCase):
    def setUp(self):
        super().setUp()
        self.show = TvShow.objects.create(tmdb_id=1399, title="Severance")
        self.season = TvSeason.objects.create(show=self.show, season_number=2, episode_count=10)
        self.episodes = [
            TvEpisode.objects.create(season=self.season, episode_number=n) for n in (1, 5)
        ]

    def _stood(self, peer, episode, stands, published):
        """Store a peer's viewing of an episode, carrying where the series stands."""
        self.counter += 1
        return FediRemoteTvReview.objects.create(
            audience="public",
            ap_id=f"{peer.id}/notes/{self.counter}",
            remote_actor=peer,
            episode=episode,
            watch_state="complete",
            stands=stands,
            published=published,
        )

    def test_the_furthest_episode_somebody_watched_is_the_line_beside_them(self):
        bob = self.follow(self._member("bob"))
        for episode in self.episodes:
            TvWatch.objects.create(user=bob, episode=episode, watched_date=timezone.now())

        (row,) = circle_on(self.show, self.reader)

        self.assertEqual(row["reached"], "S02E05")
        self.assertEqual(row["state"], "watching")

    def test_a_series_somebody_gave_up_on_says_so(self):
        bob = self.follow(self._member("bob"))
        TvProgress.objects.create(user=bob, show=self.show, state=TvProgress.DROPPED)

        self.assertEqual(self.states(self.show), {"@bob": "dropped"})

    def test_a_peer_who_gave_up_says_so_too(self):
        carol = self.peer("carol")
        FediRemoteTvReview.objects.create(
            audience="public",
            ap_id="https://peer.example/notes/3",
            remote_actor=carol,
            show=self.show,
            watch_state="dropped",
        )

        self.assertEqual(self.states(self.show), {"@carol@peer.example": "dropped"})

    def test_a_peer_whose_entries_say_nothing_of_the_series_is_watching_it(self):
        # Every server that is not one of ours, and every note of ours written
        # before an episode said how its series was going: the episode watched is
        # all there is, and nothing more is claimed than that they watched it.
        carol = self.peer("carol")
        FediRemoteTvReview.objects.create(
            audience="public",
            ap_id="https://peer.example/notes/4",
            remote_actor=carol,
            episode=self.episodes[1],
            watch_state="complete",
        )

        (row,) = circle_on(self.show, self.reader)

        self.assertEqual(row["state"], "watching")
        self.assertEqual(row["reached"], "S02E05")

    def test_a_peer_who_gave_up_after_watching_episodes_says_so(self):
        # It used to read as somebody still watching: an episode is atomic, so
        # its own standing is "complete" whatever the series is doing, and the
        # series' rode in the note unread. They watched two and stopped.
        carol = self.peer("carol")
        for n, episode in enumerate(self.episodes):
            FediRemoteTvReview.objects.create(
                audience="public",
                ap_id=f"https://peer.example/notes/5{n}",
                remote_actor=carol,
                episode=episode,
                watch_state="complete",
                stands="dropped",
            )

        (row,) = circle_on(self.show, self.reader)

        self.assertEqual(row["state"], "dropped")
        # Still the furthest they got — giving up is where they stand, not how
        # far they went.
        self.assertEqual(row["reached"], "S02E05")

    def test_the_entry_published_last_is_where_the_series_stands(self):
        # A collection is read newest first, so backfilling a peer files their
        # oldest entry under the highest id. Reading the row stored last had
        # somebody who gave up and came back to finish still abandoning it.
        carol = self.peer("carol")
        now = timezone.now()
        self._stood(carol, self.episodes[1], "complete", now)
        self._stood(carol, self.episodes[0], "dropped", now - datetime.timedelta(days=30))

        self.assertEqual(self.states(self.show), {"@carol@peer.example": "watched"})

    def test_an_entry_naming_no_moment_stands_behind_one_that_does(self):
        # Notes written before an entry carried the moment it was published: the
        # dated one is the only one that can be placed, so it is the one read.
        carol = self.peer("carol")
        self._stood(carol, self.episodes[1], "complete", timezone.now())
        self._stood(carol, self.episodes[0], "dropped", None)

        self.assertEqual(self.states(self.show), {"@carol@peer.example": "watched"})

    def test_entries_naming_no_moment_at_all_leave_the_last_stored_standing(self):
        carol = self.peer("carol")
        self._stood(carol, self.episodes[1], "complete", None)
        self._stood(carol, self.episodes[0], "dropped", None)

        self.assertEqual(self.states(self.show), {"@carol@peer.example": "dropped"})

    def test_two_entries_naming_the_same_instant_leave_the_last_stored_standing(self):
        # Neither was published after the other, so nothing but the order they
        # were written in is left to settle it.
        carol = self.peer("carol")
        instant = timezone.now()
        self._stood(carol, self.episodes[1], "complete", instant)
        self._stood(carol, self.episodes[0], "dropped", instant)

        self.assertEqual(self.states(self.show), {"@carol@peer.example": "dropped"})

    def test_what_a_peer_said_about_the_series_outranks_an_aside_on_an_episode(self):
        carol = self.peer("carol")
        FediRemoteTvReview.objects.create(
            audience="public",
            ap_id="https://peer.example/notes/60",
            remote_actor=carol,
            episode=self.episodes[0],
            watch_state="complete",
            stands="dropped",
        )
        FediRemoteTvReview.objects.create(
            audience="public",
            ap_id="https://peer.example/notes/61",
            remote_actor=carol,
            show=self.show,
            watch_state="complete",
        )

        self.assertEqual(self.states(self.show), {"@carol@peer.example": "watched"})

    def test_a_series_standing_this_server_does_not_know_is_ignored(self):
        # Remote data, read as remote data — and what is left is the reading the
        # watched episodes support on their own.
        carol = self.peer("carol")
        FediRemoteTvReview.objects.create(
            audience="public",
            ap_id="https://peer.example/notes/70",
            remote_actor=carol,
            episode=self.episodes[0],
            watch_state="complete",
            stands="halfway",
        )

        (row,) = circle_on(self.show, self.reader)

        self.assertEqual(row["state"], "watching")

    def test_an_episode_page_is_not_told_how_the_series_is_going(self):
        # The question an episode's page asks is about that episode. The series
        # has a page of its own, and that is where its standing belongs.
        carol = self.peer("carol")
        FediRemoteTvReview.objects.create(
            audience="public",
            ap_id="https://peer.example/notes/80",
            remote_actor=carol,
            episode=self.episodes[0],
            watch_state="complete",
            stands="dropped",
        )

        self.assertEqual(self.states(self.episodes[0]), {"@carol@peer.example": "watched"})

    def test_a_series_only_meant_to_be_watched_says_so(self):
        bob = self.follow(self._member("bob"))
        TvWatchlist.objects.create(user=bob, show=self.show)

        self.assertEqual(self.states(self.show), {"@bob": "watchlist"})

    def test_an_episode_page_asks_about_that_episode_alone(self):
        bob = self.follow(self._member("bob"))
        TvWatch.objects.create(user=bob, episode=self.episodes[0], watched_date=timezone.now())

        self.assertEqual(self.states(self.episodes[0]), {"@bob": "watched"})
        self.assertEqual(circle_on(self.episodes[1], self.reader), [])

    def test_how_far_is_always_counted_on_the_whole_series(self):
        # Season two's page said "up to S02E05" of somebody already into season
        # three, which reads as somebody who stopped there.
        later = TvSeason.objects.create(show=self.show, season_number=3, episode_count=8)
        further = TvEpisode.objects.create(season=later, episode_number=1)
        bob = self.follow(self._member("bob"))
        carol = self.peer("carol")
        for n, episode in enumerate((self.episodes[0], further)):
            TvWatch.objects.create(user=bob, episode=episode, watched_date=timezone.now())
            FediRemoteTvReview.objects.create(
                audience="public",
                ap_id=f"https://peer.example/notes/9{n}",
                remote_actor=carol,
                episode=episode,
                watch_state="complete",
            )

        for page, state in (
            (self.show, "watching"),
            (self.season, "watching"),
            # The episode's page keeps its own badge; only the reach is the series'.
            (self.episodes[0], "watched"),
        ):
            with self.subTest(page=page):
                rows = {row["handle"]: row for row in circle_on(page, self.reader)}
                self.assertEqual(set(rows), {"@bob", "@carol@peer.example"})
                for row in rows.values():
                    self.assertEqual((row["state"], row["reached"]), (state, "S03E01"))

    def test_somebody_who_saw_nothing_of_a_season_is_not_on_its_page(self):
        later = TvSeason.objects.create(show=self.show, season_number=3, episode_count=8)
        further = TvEpisode.objects.create(season=later, episode_number=1)
        bob = self.follow(self._member("bob"))
        TvWatch.objects.create(user=bob, episode=further, watched_date=timezone.now())

        self.assertEqual(circle_on(self.season, self.reader), [])
        self.assertEqual(circle_on(self.episodes[0], self.reader), [])
        (row,) = circle_on(later, self.reader)
        self.assertEqual(row["reached"], "S03E01")

    def test_a_four_figure_episode_number_does_not_wrap_into_the_season(self):
        # An absolute-numbered series really does reach four figures, and the
        # furthest episode is packed into one number to be taken a maximum of.
        long_runner = TvShow.objects.create(tmdb_id=37854, title="One Piece")
        season = TvSeason.objects.create(show=long_runner, season_number=1, episode_count=1100)
        episode = TvEpisode.objects.create(season=season, episode_number=1100)
        bob = self.follow(self._member("bob"))
        TvWatch.objects.create(user=bob, episode=episode, watched_date=timezone.now())

        (row,) = circle_on(long_runner, self.reader)

        self.assertEqual(row["reached"], "S01E1100")


class TheGradeThoseAccountsGaveTests(CircleTestCase):
    def setUp(self):
        super().setUp()
        self.movie = complete_movie()

    def _graded(self, name, rating):
        member = self.follow(self._member(name))
        Watched.objects.create(
            user=member, movie=self.movie, watched_date=timezone.now(), rating=rating
        )

    def test_an_average_of_one_person_is_not_an_average(self):
        self._graded("bob", 4.0)

        self.assertEqual(circle_rating(circle_on(self.movie, self.reader)), (None, 1))

    def test_two_graders_make_one(self):
        self._graded("bob", 4.0)
        self._graded("dana", 3.0)

        self.assertEqual(circle_rating(circle_on(self.movie, self.reader)), (3.5, 2))

    def test_somebody_who_only_meant_to_watch_it_is_not_counted(self):
        self._graded("bob", 4.0)
        self._graded("dana", 3.0)
        Watchlist.objects.create(user=self.follow(self._member("eve")), movie=self.movie)

        self.assertEqual(circle_rating(circle_on(self.movie, self.reader))[1], 2)


class TheBlockCostsTheSameHoweverManyTests(CircleTestCase):
    """A member may follow hundreds of people, and a page draws one of these."""

    def setUp(self):
        super().setUp()
        self.movie = complete_movie()

    def _watchers(self, count, start=0):
        for n in range(start, start + count):
            member = self.follow(self._member(f"member{n}"))
            Watched.objects.create(
                user=member, movie=self.movie, watched_date=timezone.now(), rating=4.0
            )

    def _queries(self):
        with CaptureQueriesContext(connection) as captured:
            circle_on(self.movie, self.reader)
        return len(captured.captured_queries)

    def test_twenty_accounts_cost_what_two_did(self):
        self._watchers(2)
        two = self._queries()

        self._watchers(18, start=2)

        self.assertEqual(self._queries(), two)
