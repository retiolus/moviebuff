"""Where a member stands on a series is counted from the episodes underneath.

Ticking an episode is a fact about its season and about its series too. Reading
that back by counting episodes on every shelf page would cost a query per series,
so it is counted once on the way in and stored — and the rules it is counted by
are what this module pins.

Three of them are easy to get wrong and matter most. A run is only *watched* once
every episode the catalogue announces has been seen, so being up to date with a
season still coming out reads as under way rather than as over. A count may raise
a standing or contradict one, but never lower a declaration: somebody who marked a
series watched from a list that named no episodes is not told they are one in and
counting when they tick a rewatch. And a counted standing publishes nothing, in
either direction — the viewing that got there is the statement, and a count going
away is nobody unsaying anything.
"""

from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from fedi.models import FediActivity
from tv.models import TvEpisode, TvProgress, TvSeason, TvShow, TvWatch
from tv.services.entries import catch_up
from tv.services.progress import recompute_progress, set_progress
from tv.services.removals import unmark_watched
from tv.services.viewings import quick_watch, set_watched


class RollUpTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("alice", password="pwd")
        cls.show = TvShow.objects.create(tmdb_id=1, title="The Leftovers")
        cls.aired = timezone.localdate() - timedelta(days=30)

    def setUp(self):
        self.season = self._season(1, 3)
        self.episodes = list(self.season.episodes.order_by("episode_number"))

    def _season(self, number, held, *, aired=True):
        season = TvSeason.objects.create(show=self.show, season_number=number, episode_count=held)
        for n in range(1, held + 1):
            TvEpisode.objects.create(
                season=season, episode_number=n, air_date=self.aired if aired else None
            )
        return season

    def tick(self, *episodes):
        for episode in episodes:
            quick_watch(self.user, episode)

    def state(self, container):
        field = "season" if isinstance(container, TvSeason) else "show"
        row = TvProgress.objects.live().filter(user=self.user, **{field: container}).first()
        return row.state if row else None

    # --- Upwards ------------------------------------------------------------

    def test_a_season_part_way_through_is_under_way(self):
        self.tick(self.episodes[0])
        self.assertEqual(self.state(self.season), TvProgress.WATCHING)

    def test_a_season_whose_every_episode_is_seen_is_watched(self):
        # The rule the old design refused outright: ticking episodes was progress
        # and never a claim on the season, so a season finished one episode at a
        # time stayed on no shelf at all.
        self.tick(*self.episodes)
        self.assertEqual(self.state(self.season), TvProgress.WATCHED)

    def test_finishing_every_season_carries_the_series_up_with_it(self):
        second = self._season(2, 2)
        self.tick(*self.episodes, *second.episodes.all())
        self.assertEqual(self.state(self.show), TvProgress.WATCHED)

    def test_a_series_with_one_season_left_over_is_only_under_way(self):
        self._season(2, 2)
        self.tick(*self.episodes)
        self.assertEqual(self.state(self.show), TvProgress.WATCHING)

    def test_a_counted_standing_is_marked_as_counted(self):
        self.tick(self.episodes[0])
        row = TvProgress.objects.get(user=self.user, season=self.season)
        self.assertTrue(row.derived)

    # --- What "finished" means while a run is still coming out --------------

    def test_being_up_to_date_with_a_season_still_short_is_not_finishing_it(self):
        # TMDB says the season holds three; only two rows are catalogued so far.
        # Seeing both is being up to date, which is not the same as being done.
        season = TvSeason.objects.create(show=self.show, season_number=3, episode_count=3)
        aired = [
            TvEpisode.objects.create(season=season, episode_number=n, air_date=self.aired)
            for n in (1, 2)
        ]
        self.tick(*aired)
        self.assertEqual(self.state(season), TvProgress.WATCHING)

    def test_a_series_with_another_episode_dated_ahead_is_never_finished(self):
        # The series only. The season is answered by its own episodes — judging it
        # by the series' next episode kept every completed season of every
        # returning show on "watching" for ever.
        self.show.next_air_date = timezone.localdate() + timedelta(days=7)
        self.show.save()
        self.tick(*self.episodes)
        self.assertEqual(self.state(self.season), TvProgress.WATCHED)
        self.assertEqual(self.state(self.show), TvProgress.WATCHING)

    def test_the_specials_are_not_what_a_series_is_finished_by(self):
        self._season(0, 2)
        self.tick(*self.episodes)
        self.assertEqual(self.state(self.show), TvProgress.WATCHED)

    # --- A count against a word ---------------------------------------------

    def test_an_episode_watched_says_a_series_was_not_dropped_after_all(self):
        set_progress(self.user, self.show, TvProgress.DROPPED)
        self.tick(self.episodes[0])
        self.assertEqual(self.state(self.show), TvProgress.WATCHING)

    def test_a_count_never_lowers_a_declaration(self):
        second = self._season(2, 2)
        set_progress(self.user, self.show, TvProgress.WATCHED)
        self.tick(self.episodes[0])
        self.assertEqual(self.state(self.show), TvProgress.WATCHED)
        self.assertFalse(TvProgress.objects.get(user=self.user, show=self.show).derived)
        self.assertEqual(self.state(second), None)

    def test_a_declaration_the_count_agrees_with_stays_the_member_s_own(self):
        set_progress(self.user, self.season, TvProgress.WATCHED)
        self.tick(*self.episodes)
        self.assertFalse(TvProgress.objects.get(user=self.user, season=self.season).derived)

    # --- Downwards, and back ------------------------------------------------

    def test_one_tap_on_a_season_ticks_the_episodes_underneath(self):
        quick_watch(self.user, self.season)
        seen = TvWatch.objects.filter(user=self.user, episode__season=self.season)
        self.assertEqual(seen.count(), 3)

    def test_one_tap_never_ticks_an_episode_still_to_come(self):
        season = TvSeason.objects.create(show=self.show, season_number=4, episode_count=2)
        TvEpisode.objects.create(season=season, episode_number=1, air_date=self.aired)
        TvEpisode.objects.create(
            season=season, episode_number=2, air_date=timezone.localdate() + timedelta(days=3)
        )
        quick_watch(self.user, season)
        self.assertEqual(TvWatch.objects.filter(user=self.user, episode__season=season).count(), 1)
        self.assertEqual(self.state(season), TvProgress.WATCHING)

    def test_taking_back_the_last_tick_takes_back_the_counted_standing(self):
        self.tick(self.episodes[0])
        TvWatch.objects.filter(user=self.user, episode=self.episodes[0]).delete()
        recompute_progress(self.user, self.episodes[0])
        self.assertIsNone(self.state(self.season))

    def test_a_declaration_a_count_contradicted_is_spent(self):
        # "Dropped", then an episode watched — which says plainly it was not
        # dropped — then that viewing removed. What is left is nothing, not the
        # old word: the row holds one standing, and the count wrote over it.
        # Bringing "dropped" back would mean keeping a second column for a
        # sentence the member had already been shown to have moved past.
        set_progress(self.user, self.season, TvProgress.DROPPED)
        self.tick(self.episodes[0])
        TvWatch.objects.filter(user=self.user, episode=self.episodes[0]).delete()
        recompute_progress(self.user, self.episodes[0])
        self.assertIsNone(self.state(self.season))

    def test_a_declaration_no_count_ever_touched_is_left_alone(self):
        set_progress(self.user, self.season, TvProgress.DROPPED)
        recompute_progress(self.user, self.episodes[0])
        self.assertEqual(self.state(self.season), TvProgress.DROPPED)

    def test_unmarking_a_season_keeps_what_the_member_graded_and_recounts(self):
        set_watched(self.user, self.season, episodes_watched=self.episodes)
        graded = TvWatch.objects.filter(user=self.user, episode=self.episodes[1]).get()
        graded.rating = 4.0
        graded.save()

        unmark_watched(self.user, self.season)

        # The graded viewing was deliberate, not part of the sweep, so it
        # survives — and one episode seen is a season under way, not a blank one.
        self.assertTrue(TvWatch.objects.filter(user=self.user, episode=self.episodes[1]).exists())
        self.assertEqual(self.state(self.season), TvProgress.WATCHING)


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class ACountSaysNothingOnTheWireTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("alice", password="pwd")
        cls.show = TvShow.objects.create(tmdb_id=2, title="Twin Peaks")
        cls.season = TvSeason.objects.create(show=cls.show, season_number=1, episode_count=2)
        cls.episodes = [
            TvEpisode.objects.create(season=cls.season, episode_number=n) for n in (1, 2)
        ]

    def _tick(self):
        """Tick an episode without letting its own viewing note muddy the count."""
        TvWatch.objects.bulk_create(
            [TvWatch(user=self.user, episode=self.episodes[0], watched_date=timezone.now())]
        )

    def test_writing_a_counted_standing_raises_no_note(self):
        self._tick()
        before = FediActivity.objects.count()

        recompute_progress(self.user, self.episodes[0])

        self.assertEqual(TvProgress.objects.filter(user=self.user).count(), 2)
        self.assertEqual(FediActivity.objects.count(), before)

    def test_taking_a_counted_standing_back_raises_no_note(self):
        self._tick()
        recompute_progress(self.user, self.episodes[0])
        before = FediActivity.objects.count()

        TvWatch.objects.filter(user=self.user, episode=self.episodes[0]).delete()
        recompute_progress(self.user, self.episodes[0])

        # Nobody said it, so there is nothing to unsay.
        self.assertFalse(TvProgress.objects.filter(user=self.user).exists())
        self.assertEqual(FediActivity.objects.count(), before)

    def test_a_standing_the_member_typed_still_speaks(self):
        before = FediActivity.objects.count()
        set_progress(self.user, self.season, TvProgress.DROPPED)
        self.assertEqual(FediActivity.objects.count(), before + 1)
        self.assertEqual(
            FediActivity.objects.latest("pk").payload["object"]["watchState"], "dropped"
        )


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class WhatAViewingSaysOnTheWireTests(TestCase):
    """A viewing travels as far as the count says, never further.

    Marking a run that is still coming out is a member saying they are up to date,
    not that it is over. It reads that way here, and it has to read that way to a
    peer as well, or a shelf elsewhere shows a series finished that its own owner's
    page calls under way.
    """

    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("alice", password="pwd")
        cls.show = TvShow.objects.create(tmdb_id=3, title="Severance")
        cls.aired = timezone.localdate() - timedelta(days=30)

    def _season(self, number, held, catalogued):
        season = TvSeason.objects.create(show=self.show, season_number=number, episode_count=held)
        return season, [
            TvEpisode.objects.create(season=season, episode_number=n, air_date=self.aired)
            for n in range(1, catalogued + 1)
        ]

    def wire_state_of(self, row):
        row.refresh_from_db()
        return row.activity.payload["object"]["watchState"]

    def test_a_finished_season_travels_as_complete(self):
        season, episodes = self._season(1, 2, 2)
        watch = set_watched(self.user, season, episodes_watched=episodes)
        self.assertEqual(self.wire_state_of(watch), "complete")

    def test_a_season_still_coming_out_travels_as_progress(self):
        # TMDB says nine; two have been catalogued and both are seen. Up to date.
        season, episodes = self._season(2, 9, 2)
        watch = set_watched(self.user, season, episodes_watched=episodes)
        self.assertEqual(self.wire_state_of(watch), "progress")

    def test_an_episode_is_atomic_and_always_travels_as_complete(self):
        # Ticked one at a time, so the note is the run's rather than the
        # viewing's — see tv.models.TvWatchSession. The state is the same either
        # way: an episode is seen or it is not.
        _season, episodes = self._season(3, 9, 2)
        watch = quick_watch(self.user, episodes[0])
        self.assertEqual(self.wire_state_of(watch.session), "complete")


class ASeasonIsAnsweredByItsOwnEpisodesTests(TestCase):
    """A season entirely aired and entirely seen is finished, whatever the series does.

    It used to be judged by the series' own next episode, so any show that was
    coming back kept every one of its completed seasons on "watching" for ever —
    which is most shows, and the seasons a member is proudest of finishing.
    """

    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("alice", password="pwd")
        cls.show = TvShow.objects.create(
            tmdb_id=9,
            title="Severance",
            next_air_date=timezone.localdate() + timedelta(days=90),
        )
        cls.season = TvSeason.objects.create(show=cls.show, season_number=1, episode_count=2)
        cls.episodes = [
            TvEpisode.objects.create(
                season=cls.season,
                episode_number=n,
                air_date=timezone.localdate() - timedelta(days=200),
            )
            for n in (1, 2)
        ]

    def state(self, container):
        field = "season" if isinstance(container, TvSeason) else "show"
        row = TvProgress.objects.live().filter(user=self.user, **{field: container}).first()
        return row.state if row else None

    def test_the_finished_season_reads_watched(self):
        for episode in self.episodes:
            quick_watch(self.user, episode)
        self.assertEqual(self.state(self.season), TvProgress.WATCHED)

    def test_the_series_still_reads_under_way(self):
        for episode in self.episodes:
            quick_watch(self.user, episode)
        self.assertEqual(self.state(self.show), TvProgress.WATCHING)

    def test_a_season_with_an_episode_still_to_come_is_not_finished(self):
        later = TvSeason.objects.create(show=self.show, season_number=2, episode_count=2)
        aired = TvEpisode.objects.create(
            season=later, episode_number=1, air_date=timezone.localdate() - timedelta(days=7)
        )
        TvEpisode.objects.create(
            season=later, episode_number=2, air_date=timezone.localdate() + timedelta(days=7)
        )
        quick_watch(self.user, aired)
        self.assertEqual(self.state(later), TvProgress.WATCHING)


class GivingUpTakenBackOnlyByALaterEpisodeTests(TestCase):
    """A hand-set "dropped" goes only when an episode dated after it is logged, by any path."""

    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("dora", password="pwd")
        cls.show = TvShow.objects.create(tmdb_id=3, title="Lost")
        aired = timezone.localdate() - timedelta(days=60)
        cls.season = TvSeason.objects.create(show=cls.show, season_number=1, episode_count=3)
        cls.episodes = [
            TvEpisode.objects.create(season=cls.season, episode_number=n, air_date=aired)
            for n in (1, 2, 3)
        ]

    def setUp(self):
        self.client.force_login(self.user)
        set_progress(self.user, self.season, TvProgress.DROPPED)
        TvProgress.objects.filter(user=self.user, season=self.season).update(
            updated_at=timezone.now() - timedelta(days=10)
        )

    def day(self, days_ago):
        return (timezone.localdate() - timedelta(days=days_ago)).isoformat()

    def moment(self, days_ago):
        return timezone.now() - timedelta(days=days_ago)

    def still_dropped(self):
        return (
            TvProgress.objects.live()
            .filter(user=self.user, season=self.season, state=TvProgress.DROPPED)
            .exists()
        )

    def test_the_log_form_dated_after_the_drop_takes_it_back(self):
        self.client.post(
            reverse("tv_log", args=["episode", self.episodes[0].pk]),
            {"watched_date": self.day(0), "date_order": "ymd", "rating": "", "review": ""},
        )
        self.assertFalse(self.still_dropped())

    def test_the_log_form_dated_before_the_drop_leaves_it(self):
        self.client.post(
            reverse("tv_log", args=["episode", self.episodes[0].pk]),
            {"watched_date": self.day(20), "date_order": "ymd", "rating": "", "review": ""},
        )
        self.assertTrue(self.still_dropped())

    def test_a_catch_up_dated_before_the_drop_leaves_it(self):
        catch_up(self.user, [self.episodes[0]], watched_date=self.moment(20))

        self.assertTrue(TvWatch.objects.filter(user=self.user, episode=self.episodes[0]).exists())
        self.assertTrue(self.still_dropped())

    def test_a_catch_up_dated_after_the_drop_takes_it_back(self):
        catch_up(self.user, [self.episodes[0]], watched_date=self.moment(2))

        self.assertFalse(self.still_dropped())

    def test_the_season_picker_dated_before_the_drop_leaves_it(self):
        self.client.post(
            reverse("tv_mark_watched", args=["season", self.season.pk]),
            {
                "watched_date": self.day(20),
                "date_order": "ymd",
                "rating": "",
                "review": "",
                "visibility": "public",
                "episode": [self.episodes[0].pk],
            },
        )
        self.assertTrue(TvWatch.objects.filter(user=self.user, episode=self.episodes[0]).exists())
        self.assertTrue(self.still_dropped())

    def test_the_episode_picker_dated_after_the_drop_takes_it_back(self):
        self.client.post(
            reverse("tv_mark_watched", args=["episode", self.episodes[0].pk]),
            {"watched_date": self.day(0), "date_order": "ymd", "rating": "", "review": ""},
        )
        self.assertFalse(self.still_dropped())

    def test_an_undated_viewing_never_takes_it_back(self):
        self.client.post(
            reverse("tv_log", args=["episode", self.episodes[0].pk]),
            {"watched_date": "", "date_order": "ymd", "rating": "", "review": ""},
        )
        self.assertTrue(self.still_dropped())
