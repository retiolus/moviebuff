"""A page's history answers for everything under it, folded into gestures.

The series page used to draw two lines however much had happened: the history
filtered on one column, so a season marked whole and its ten episodes ticked off
left the series with its own row and nothing else. It reads downwards now — a
series answers for its seasons and their episodes, a season for its episodes, an
episode for itself.

Reading downwards forces two things that were free before. A row from below has
to name what it is about, or rows drawn from three levels are indistinguishable
— and a row about the page itself must not, or its own page repeats its heading
down every line. And every control has to aim at the row's own subject: a Delete
that assumed the page's subject was right exactly once and wrong on every row
beneath it.

What is listed is gestures, not writes. The ten episodes a viewing swept in are
that viewing, and the six ticked off in a run are that run; both fold into the
row that caused them rather than burying it.
"""

from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from fedi.models import FediActivity
from notifications.tests.harness import a_member
from tv.models import (
    TvEpisode,
    TvProgress,
    TvSeason,
    TvShow,
    TvWatch,
    TvWatchlist,
    TvWatchSession,
)
from tv.selectors import subject_history
from tv.services.progress import set_progress
from tv.services.runs import settle_watch_session
from tv.services.viewings import quick_watch, set_watched
from tv.services.watchlist import set_watchlist
from tv.tests.factories import rewritten


class HistoryReadsDownwardsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("alice", password="pwd")
        cls.show = TvShow.objects.create(tmdb_id=1, title="The Leftovers")

    def setUp(self):
        self.s1, self.e1 = self._season(1, 3)
        self.s2, self.e2 = self._season(2, 2)

    def _season(self, number, held):
        season = TvSeason.objects.create(show=self.show, season_number=number, episode_count=held)
        return season, [
            TvEpisode.objects.create(season=season, episode_number=n) for n in range(1, held + 1)
        ]

    def kinds(self, subject):
        return [row["kind"] for row in subject_history(subject, self.user)]

    def test_the_latest_gesture_is_on_top(self):
        set_watchlist(self.user, self.show)
        TvWatchlist.objects.filter(user=self.user).update(
            added_date=timezone.now() - timedelta(days=30)
        )
        set_watched(self.user, self.s2, episodes_watched=self.e2)

        self.assertEqual(self.kinds(self.show), ["watch", "watchlist"])

    def labels(self, subject):
        return [row["label"] for row in subject_history(subject, self.user)]

    def test_a_series_answers_for_what_happened_in_its_seasons(self):
        set_watched(self.user, self.s1, episodes_watched=self.e1)
        # The viewing of season one is a gesture of the member's, and reaches the
        # series' page named — unlike the standing it settled, which the count
        # wrote and nobody said.
        self.assertIn("Season 1", self.labels(self.show))

    def test_a_season_answers_only_for_itself(self):
        set_watched(self.user, self.s1, episodes_watched=self.e1)
        set_watched(self.user, self.s2, episodes_watched=self.e2)
        labels = self.labels(self.s1)
        self.assertNotIn("Season 2", labels)
        # And its own rows are drawn nameless. The heading above them is the
        # name; repeating it wrote "Season 1" down the whole of its own page.
        self.assertEqual(set(labels), {""})

    def test_an_episode_answers_only_for_itself(self):
        quick_watch(self.user, self.e1[0])
        quick_watch(self.user, self.e1[1])
        rows = subject_history(self.e1[0], self.user)
        # The run reaches this page because one of its ticks is this episode, and
        # is drawn as that episode. So it neither names it — the heading has —
        # nor unfolds a list holding only it.
        self.assertEqual([row["kind"] for row in rows], ["session"])
        self.assertEqual(rows[0]["label"], "")
        self.assertEqual(rows[0]["children"], [])

    def test_nothing_of_another_series_ever_reaches_the_page(self):
        other = TvShow.objects.create(tmdb_id=2, title="Twin Peaks")
        season = TvSeason.objects.create(show=other, season_number=1, episode_count=1)
        set_watched(
            self.user,
            season,
            episodes_watched=[TvEpisode.objects.create(season=season, episode_number=1)],
        )
        self.assertEqual(subject_history(self.show, self.user), [])


class GesturesNotWritesTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("alice", password="pwd")
        cls.show = TvShow.objects.create(tmdb_id=3, title="Show")
        cls.season = TvSeason.objects.create(show=cls.show, season_number=1, episode_count=10)
        cls.episodes = [
            TvEpisode.objects.create(season=cls.season, episode_number=n) for n in range(1, 11)
        ]

    def rows(self, subject):
        return subject_history(subject, self.user)

    def test_ten_episodes_swept_in_by_one_viewing_are_one_row(self):
        set_watched(self.user, self.season, episodes_watched=self.episodes)
        watches = [row for row in self.rows(self.show) if row["kind"] == "watch"]
        self.assertEqual(len(watches), 1)
        self.assertEqual(len(watches[0]["children"]), 10)

    def test_the_episodes_a_run_ticked_off_fold_into_the_run(self):
        for episode in self.episodes[:4]:
            quick_watch(self.user, episode)
        runs = [row for row in self.rows(self.show) if row["kind"] == "session"]
        self.assertEqual(len(runs), 1)
        self.assertEqual(len(runs[0]["children"]), 4)
        self.assertEqual([row["kind"] for row in self.rows(self.show)].count("watch"), 0)

    def test_an_episode_somebody_graded_keeps_a_row_of_its_own(self):
        # Saying something about one episode is a gesture, not a sweep, so it is
        # never folded away into the viewing above it.
        set_watched(self.user, self.season, episodes_watched=self.episodes)
        TvWatch.objects.filter(user=self.user, episode=self.episodes[2]).update(rating=5.0)
        rows = self.rows(self.show)
        graded = [row for row in rows if row["label"] == "S01E03"]
        self.assertEqual(len(graded), 1)
        self.assertEqual(graded[0]["rating"], 5.0)

    def test_a_tick_nobody_swept_in_keeps_its_own_row(self):
        # An imported tick answers to no viewing above it and no run; it is the whole gesture.
        TvWatch.objects.create(
            user=self.user, episode=self.episodes[0], watched_date=timezone.now()
        )
        self.assertEqual([row["label"] for row in self.rows(self.show)], ["S01E01"])

    def test_a_standing_and_an_intention_each_show_at_their_own_level(self):
        set_watchlist(self.user, self.season)
        set_progress(self.user, self.show, TvProgress.DROPPED)
        rows = self.rows(self.show)
        # The standing is about the series, which is the page: named by the
        # heading, so the row leaves it out. The intention is about a season
        # under it, and has to say which.
        self.assertEqual(
            {(row["kind"], row["label"]) for row in rows},
            {("watchlist", "Season 1"), ("progress", "")},
        )


class NothingIsSaidTwiceTests(TestCase):
    """A row, and under it the same row again.

    Two ways a history repeated itself. A run of one episode is drawn as that
    episode and then unfolded a list holding only it. And a standing the count
    wrote — nobody's gesture, and never published — was drawn beside the run that
    caused it, under the same badge and the same date, offering a Delete that
    cleared a row the recount wrote straight back.
    """

    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("alice", password="pwd")
        cls.show = TvShow.objects.create(tmdb_id=7, title="Show")
        cls.season = TvSeason.objects.create(show=cls.show, season_number=1, episode_count=3)
        cls.episodes = [
            TvEpisode.objects.create(season=cls.season, episode_number=n) for n in (1, 2, 3)
        ]

    def rows(self, subject, kind):
        return [row for row in subject_history(subject, self.user) if row["kind"] == kind]

    def test_an_evening_of_one_episode_folds_nothing_under_itself(self):
        quick_watch(self.user, self.episodes[0])
        row = self.rows(self.season, "session")[0]
        self.assertEqual(row["label"], "S01E01")
        self.assertEqual(row["children"], [])

    def test_an_evening_of_several_still_says_which(self):
        for episode in self.episodes[:2]:
            quick_watch(self.user, episode)
        row = self.rows(self.season, "session")[0]
        self.assertEqual([child["label"] for child in row["children"]], ["S01E01", "S01E02"])

    def test_a_standing_the_count_wrote_is_not_a_gesture(self):
        quick_watch(self.user, self.episodes[0])
        self.assertTrue(TvProgress.objects.filter(user=self.user, derived=True).exists())
        self.assertEqual(self.rows(self.season, "progress"), [])

    def test_a_standing_the_member_typed_stays_and_can_be_taken_back(self):
        set_progress(self.user, self.season, TvProgress.DROPPED)
        row = self.rows(self.season, "progress")[0]
        self.assertTrue(row["typed"])

    def test_the_page_offers_no_press_that_would_change_nothing(self):
        # Clearing a counted standing deletes a row the recount writes back in
        # the same breath, so the card refuses to offer it. The history did.
        quick_watch(self.user, self.episodes[0])
        self.client.force_login(self.user)
        clear = reverse("tv_clear_progress", args=["season", self.season.id])
        self.assertNotContains(self.client.get(self.season.get_absolute_url()), clear)


class EveryControlAimsAtItsOwnRowTests(TestCase):
    """The regression reading downwards would otherwise introduce silently."""

    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("alice", password="pwd")
        cls.show = TvShow.objects.create(tmdb_id=4, title="Show")
        cls.season = TvSeason.objects.create(show=cls.show, season_number=1, episode_count=1)
        TvEpisode.objects.create(season=cls.season, episode_number=1)

    def setUp(self):
        self.client.force_login(self.user)

    def test_a_row_carries_the_subject_it_is_about_not_the_page_s(self):
        set_watchlist(self.user, self.season)
        row = subject_history(self.show, self.user)[0]
        self.assertEqual((row["action_level"], row["action_id"]), ("season", self.season.pk))

    def test_the_series_page_offers_to_clear_the_season_s_own_entry(self):
        set_watchlist(self.user, self.season)
        response = self.client.get(self.show.get_absolute_url())
        self.assertContains(
            response, reverse("tv_watchlist_remove", args=["season", self.season.id])
        )
        # And never the series', which the member never put on any list.
        self.assertNotContains(
            response, reverse("tv_watchlist_remove", args=["show", self.show.id])
        )

    def test_a_viewing_already_taken_back_offers_no_edit_or_delete(self):
        watch = TvWatch.objects.create(
            user=self.user,
            season=self.season,
            watched_date=timezone.now() - timedelta(days=3),
            removed_at=timezone.now() - timedelta(days=2),
        )
        response = self.client.get(self.season.get_absolute_url())

        self.assertNotContains(response, reverse("tv_edit_watch", args=[watch.id]))
        self.assertNotContains(response, reverse("tv_delete_watch", args=[watch.id]))


class TheFoldSurvivesARedatingTests(TestCase):
    """Folding by a shared date would come undone the moment a season is redated.

    A season marked part-way through is dated the day it was started; finishing it
    weeks later moves that date to the day it was finished, here and on every
    server holding the note. A history that matched a viewing to its episodes by
    their dates would unfold ten rows at exactly that moment. The column says it
    instead.
    """

    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("alice", password="pwd")
        cls.show = TvShow.objects.create(tmdb_id=5, title="Show")
        cls.season = TvSeason.objects.create(show=cls.show, season_number=1, episode_count=3)
        cls.episodes = [
            TvEpisode.objects.create(season=cls.season, episode_number=n) for n in (1, 2, 3)
        ]

    def test_the_swept_episodes_stay_folded_after_the_viewing_moves(self):
        started = timezone.now() - timezone.timedelta(days=10)
        set_watched(
            self.user, self.season, episodes_watched=self.episodes[:2], watched_date=started
        )
        watches = [row for row in subject_history(self.show, self.user) if row["kind"] == "watch"]
        self.assertEqual(len(watches[0]["children"]), 2)

        # Finishing it now drags the viewing forward, away from its episodes' day.
        quick_watch(self.user, self.episodes[2])

        watches = [row for row in subject_history(self.show, self.user) if row["kind"] == "watch"]
        self.assertEqual(len(watches), 1)
        self.assertEqual(len(watches[0]["children"]), 2)
        self.assertGreater(watches[0]["when"], started)


class TheHistoryNeverReadsUpwardTests(TestCase):
    """A page answers for what is under it, and never points at what is above.

    Two ways it did. A run that reached a second season is *about* the series, so
    a season page drew it labelled with the series and linked to the series' page.
    And an episode swept in by a season's viewing was folded into that viewing — which
    an episode page cannot draw — so the episode's own history came out empty.
    """

    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("alice", password="pwd")
        cls.show = TvShow.objects.create(tmdb_id=6, title="Show")

    def setUp(self):
        self.s1, self.e1 = self._season(1, 2)
        self.s2, self.e2 = self._season(2, 2)

    def _season(self, number, held):
        season = TvSeason.objects.create(show=self.show, season_number=number, episode_count=held)
        return season, [
            TvEpisode.objects.create(season=season, episode_number=n) for n in range(1, held + 1)
        ]

    def _a_run_holding_both_seasons(self):
        """A run about the series, as one opened before runs stopped crossing.

        Assembled rather than ticked: a tick in another season opens a run of its
        own now, and the rows that predate that rule are exactly what this page
        still has to know how to draw.
        """
        quick_watch(self.user, self.e1[0])
        run = TvWatchSession.objects.get(user=self.user)
        quick_watch(self.user, self.e2[0])
        TvWatch.objects.filter(user=self.user, episode=self.e2[0]).update(session=run)
        TvWatchSession.objects.exclude(pk=run.pk).delete()
        return settle_watch_session(run, run.last_tick_at)

    def test_a_run_that_grew_past_the_page_is_drawn_as_what_it_did_here(self):
        self._a_run_holding_both_seasons()
        # The run is about the series. On season one's page it must still be
        # about season one.
        row = [r for r in subject_history(self.s1, self.user) if r["kind"] == "session"][0]
        self.assertEqual(row["level"], "season")
        self.assertEqual(row["url"], self.s1.get_absolute_url())
        # And on the series' own page it is what it really is.
        row = [r for r in subject_history(self.show, self.user) if r["kind"] == "session"][0]
        self.assertEqual(row["level"], "show")

    def test_an_episode_swept_in_by_a_season_viewing_still_has_a_history(self):
        set_watched(self.user, self.s1, episodes_watched=self.e1)
        rows = subject_history(self.e1[0], self.user)
        self.assertEqual([(row["kind"], row["level"]) for row in rows], [("watch", "episode")])

    def test_a_run_wears_the_badge_it_actually_reached(self):
        # Two episodes of a three-episode season is a run under way, not a season
        # finished; every run row used to wear the same green "watched".
        TvEpisode.objects.create(season=self.s1, episode_number=3)
        TvSeason.objects.filter(pk=self.s1.pk).update(episode_count=3)
        quick_watch(self.user, self.e1[0])
        quick_watch(self.user, self.e1[1])
        row = [r for r in subject_history(self.s1, self.user) if r["kind"] == "session"][0]
        self.assertEqual(row["state"], TvProgress.WATCHING)

    def test_a_run_of_one_episode_is_that_episode_seen(self):
        quick_watch(self.user, self.e1[0])
        row = [r for r in subject_history(self.e1[0], self.user) if r["kind"] == "session"][0]
        self.assertEqual(row["level"], "episode")
        self.assertEqual(row["state"], TvProgress.WATCHED)


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class ASweptEpisodeThatSpokeTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = a_member("alice", default_visibility="public")
        cls.show = TvShow.objects.create(tmdb_id=4, title="Show")

    def setUp(self):
        season = TvSeason.objects.create(show=self.show, season_number=1, episode_count=3)
        self.episodes = [
            TvEpisode.objects.create(season=season, episode_number=n) for n in (1, 2, 3)
        ]
        delivery = patch("fedi.tasks.deliver_activity.delay")
        delivery.start()
        self.addCleanup(delivery.stop)
        set_watched(self.user, season, episodes_watched=self.episodes)

    def test_an_episode_given_an_audience_of_its_own_keeps_its_row(self):
        spoke = TvWatch.objects.get(user=self.user, episode=self.episodes[1])
        rewritten(spoke, visibility="followers")

        rows = subject_history(self.show, self.user)

        self.assertEqual(
            [row["label"] for row in rows if row["kind"] == "watch"].count("S01E02"), 1
        )
        season_row = [row for row in rows if row["label"] == "Season 1"][0]
        self.assertEqual(len(season_row["children"]), 2)

    def test_one_whose_note_was_taken_down_folds_back_under_the_viewing(self):
        spoke = TvWatch.objects.get(user=self.user, episode=self.episodes[1])
        rewritten(spoke, visibility="followers")
        FediActivity.objects.filter(pk=spoke.activity_id).update(deleted_at=timezone.now())

        rows = subject_history(self.show, self.user)

        season_row = [row for row in rows if row["label"] == "Season 1"][0]
        self.assertEqual(len(season_row["children"]), 3)
