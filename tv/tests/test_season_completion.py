"""A season still airing is finished on the day its last episode is watched."""

from datetime import UTC, date, datetime, timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone, translation
from django.utils.formats import date_format

from fedi.models import FediActivity
from moviebuff.viewing_dates import Precision, read_date, start_of
from moviebuff.visibility import Visibility
from notifications.tests.harness import a_member
from tv.models import TvEpisode, TvProgress, TvSeason, TvShow, TvWatch
from tv.selectors import logged_watch
from tv.services.completion import carry_completion_up, finished_on
from tv.services.progress import recompute_progress
from tv.services.publishing import watches_rewritten
from tv.services.viewings import quick_watch, set_watched, tick_episodes
from tv.tests.factories import rewritten


def offered(form) -> str:
    """The day a log form's date box is filled with, as an ISO day."""
    return read_date(form.initial["watched_date"], order=form.date_order)[0].isoformat()


class SeasonFollowsItsEpisodesTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("alice", password="pwd")
        cls.show = TvShow.objects.create(tmdb_id=1396, title="Grand Blue Dreaming")
        cls.season = TvSeason.objects.create(show=cls.show, season_number=2, episode_count=3)
        cls.episodes = [
            TvEpisode.objects.create(season=cls.season, episode_number=n) for n in (1, 2, 3)
        ]
        cls.started = timezone.now() - timedelta(days=5)
        cls.finished = timezone.now() - timedelta(days=1)

    def mark_season(self, episodes, when):
        """Mark the season watched with only what has aired so far ticked."""
        return set_watched(
            self.user,
            self.season,
            episodes_watched=episodes,
            watched_date=when,
            rating=3.5,
        )

    def watch(self, episode, when):
        TvWatch.objects.create(user=self.user, episode=episode, watched_date=when)
        recompute_progress(self.user, episode)
        carry_completion_up(self.user, episode)

    def season_date(self):
        return logged_watch(self.season, self.user).watched_date

    def test_a_season_finished_later_is_dated_by_its_last_episode(self):
        self.mark_season(self.episodes[:2], self.started)

        self.watch(self.episodes[2], self.finished)

        self.assertEqual(self.season_date(), self.finished)

    def test_a_season_still_short_of_its_end_keeps_the_day_it_was_marked(self):
        self.mark_season(self.episodes[:1], self.started)

        self.watch(self.episodes[1], self.finished)

        self.assertEqual(self.season_date(), self.started)

    def test_the_date_only_ever_moves_forward(self):
        self.mark_season(self.episodes, self.finished)

        self.watch(self.episodes[0], self.started)

        self.assertEqual(self.season_date(), self.finished)

    def opened_log_form(self, subject):
        self.client.force_login(self.user)
        level = "season" if isinstance(subject, TvSeason) else "show"
        return self.client.get(reverse("tv_log", args=[level, subject.pk])).context["form"]

    def test_rating_a_season_already_finished_is_dated_by_its_last_episode(self):
        for episode in self.episodes:
            self.watch(episode, self.finished)
        form = self.opened_log_form(self.season)

        self.client.post(
            reverse("tv_log", args=["season", self.season.pk]),
            {"watched_date": form.initial["watched_date"], "rating": "4.0"},
        )

        self.assertEqual(self.season_date(), self.finished)

    def test_a_finished_season_or_series_offers_the_day_of_its_last_episode(self):
        for episode in self.episodes:
            self.watch(episode, self.finished)
        expected = timezone.localdate(self.finished).isoformat()
        for subject in (self.season, self.show):
            with self.subTest(subject=subject):
                self.assertEqual(offered(self.opened_log_form(subject)), expected)
        self.client.force_login(self.user)
        picker = self.client.get(reverse("tv_mark_watched", args=["season", self.season.pk]))
        self.assertEqual(offered(picker.context["form"]), expected)

    def test_a_season_rated_long_after_its_last_episode_is_published_not_pushed(self):
        # The rule for any viewing past thirty days: a record, not news.
        long_ago = timezone.now() - timedelta(days=40)
        for episode in self.episodes:
            self.watch(episode, long_ago)
        form = self.opened_log_form(self.season)

        self.client.post(
            reverse("tv_log", args=["season", self.season.pk]),
            {"watched_date": form.initial["watched_date"], "rating": "4.0"},
        )

        self.assertTrue(logged_watch(self.season, self.user).activity.backfilled)

    def test_a_season_finished_in_a_year_offers_the_year_and_no_day(self):
        for episode in self.episodes:
            TvWatch.objects.create(
                user=self.user,
                episode=episode,
                watched_date=start_of(date(2015, 1, 1), Precision.YEAR),
                watched_precision=Precision.YEAR,
            )

        with translation.override("en"):
            form = self.opened_log_form(self.season)

        self.assertEqual(form.initial["watched_date"], "2015")

    def test_a_finished_season_is_not_dated_later_than_now(self):
        # The last episode's time of day is kept for the day typed, and an
        # evening's time carried onto this morning was still to come.
        evening = (timezone.localtime() + timedelta(hours=1)).time()
        last = timezone.make_aware(
            datetime.combine(timezone.localdate() - timedelta(days=3), evening)
        )
        for episode in self.episodes:
            self.watch(episode, last)
        self.opened_log_form(self.season)

        with translation.override("en"):
            self.client.post(
                reverse("tv_log", args=["season", self.season.pk]),
                {"watched_date": date_format(timezone.localdate()), "rating": "4.0"},
            )

        self.assertLessEqual(self.season_date(), timezone.now())

    def test_a_special_left_out_of_the_count_does_not_date_the_series(self):
        specials = TvSeason.objects.create(show=self.show, season_number=0, episode_count=1)
        special = TvEpisode.objects.create(season=specials, episode_number=1)
        for episode in self.episodes:
            self.watch(episode, self.started)
        self.watch(special, self.finished)

        form = self.opened_log_form(self.show)

        self.assertEqual(offered(form), timezone.localdate(self.started).isoformat())

    def test_a_season_under_way_still_offers_today(self):
        self.watch(self.episodes[0], self.finished)

        form = self.opened_log_form(self.season)

        self.assertEqual(offered(form), timezone.localdate().isoformat())

    def test_finishing_a_season_moves_its_standing_but_writes_no_viewing(self):
        for episode in self.episodes:
            self.watch(episode, self.finished)

        # Finishing every episode does say the season is watched — that is the
        # roll-up, and it writes a standing. What it must not do is invent a
        # viewing of the season: a viewing carries a day, a grade and a review
        # nobody gave, and it is the thing that federates.
        self.assertIsNone(logged_watch(self.season, self.user))
        self.assertEqual(
            TvProgress.objects.get(user=self.user, season=self.season).state,
            TvProgress.WATCHED,
        )

    def test_re_opening_the_picker_no_longer_re_saves_the_stale_date(self):
        self.mark_season(self.episodes[:2], self.started)
        quick_watch(self.user, self.episodes[2])

        # The picker offers the date already on the viewing, which is the day
        # the run was started, not the day it was finished.
        self.mark_season(self.episodes, self.started)

        self.assertGreater(self.season_date(), self.started)

    def test_a_show_finished_later_follows_its_last_episode_too(self):
        set_watched(
            self.user,
            self.show,
            episodes_watched=self.episodes[:2],
            watched_date=self.started,
        )

        self.watch(self.episodes[2], self.finished)

        self.assertEqual(logged_watch(self.show, self.user).watched_date, self.finished)

    def test_specials_left_unwatched_do_not_hold_a_show_open(self):
        specials = TvSeason.objects.create(show=self.show, season_number=0, episode_count=1)
        TvEpisode.objects.create(season=specials, episode_number=1)
        set_watched(
            self.user,
            self.show,
            episodes_watched=self.episodes[:2],
            watched_date=self.started,
        )

        self.watch(self.episodes[2], self.finished)

        self.assertEqual(logged_watch(self.show, self.user).watched_date, self.finished)

    def test_a_show_with_an_episode_announced_is_not_finished_and_keeps_its_date(self):
        # One reckoning of "finished" for the standing and for the date: a series
        # that still has an episode dated ahead is under way on both counts.
        TvShow.objects.filter(pk=self.show.pk).update(
            next_air_date=timezone.localdate() + timedelta(days=7)
        )
        self.show.refresh_from_db()
        set_watched(
            self.user,
            self.show,
            episodes_watched=self.episodes[:2],
            watched_date=self.started,
        )

        self.watch(self.episodes[2], self.finished)

        self.assertEqual(logged_watch(self.show, self.user).watched_date, self.started)
        self.assertIsNone(finished_on(self.user, self.show))

    def test_an_import_moves_the_season_to_its_last_episode_too(self):
        self.mark_season(self.episodes[:2], self.started)
        TvWatch.objects.create(user=self.user, episode=self.episodes[2], watched_date=self.finished)

        set_watched(
            self.user,
            self.season,
            episodes_watched=self.episodes,
            watched_date=self.started,
            fill_only=True,
        )

        self.assertEqual(self.season_date(), self.finished)


@override_settings(TIME_ZONE="Europe/Paris")
class CorrectingAnEpisodeDateTests(TestCase):
    """A date the member fixes on an episode is the date the season carries.

    Both values below are fixed rather than counted off the clock, and they sit
    on either side of midnight UTC on purpose. The log form keeps the time of day
    an entry was stored with, so a viewing first logged at half past midnight in
    Paris is stored at half past ten the evening before in UTC, and stays there
    when the member moves it to another day. Asking such a value which day it is
    only gives the day the member named if it is asked in their timezone; the
    UTC day is the one before, whatever hour the suite happens to run at.
    """

    # 22:30 UTC is half past midnight the next day in Paris.
    watched_at = datetime(2026, 8, 1, 22, 30, tzinfo=UTC)
    corrected_to = date(2026, 8, 20)

    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("bob", password="pwd")
        cls.show = TvShow.objects.create(tmdb_id=42, title="Severance")
        cls.season = TvSeason.objects.create(show=cls.show, season_number=1, episode_count=1)
        cls.episode = TvEpisode.objects.create(season=cls.season, episode_number=1)

    def setUp(self):
        self.client.force_login(self.user)

    def correct_the_episode(self):
        set_watched(
            self.user,
            self.season,
            episodes_watched=[self.episode],
            watched_date=self.watched_at,
        )
        watch = TvWatch.objects.get(user=self.user, episode=self.episode)
        self.client.post(
            reverse("tv_edit_watch", args=[watch.id]),
            {"watched_date": self.corrected_to.isoformat(), "rating": "", "review": ""},
        )

    def test_correcting_an_episode_moves_the_season_it_finished(self):
        self.correct_the_episode()

        self.assertEqual(
            timezone.localdate(logged_watch(self.season, self.user).watched_date),
            self.corrected_to,
        )

    def test_the_corrected_episode_keeps_the_day_the_member_named(self):
        self.correct_the_episode()

        watch = TvWatch.objects.get(user=self.user, episode=self.episode)
        self.assertEqual(timezone.localdate(watch.watched_date), self.corrected_to)


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class TheCorrectionTravelsTests(TestCase):
    """The wrong date was wrong on every server it had reached, not only here."""

    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("carol", password="pwd")
        cls.show = TvShow.objects.create(tmdb_id=7, title="Grand Blue Dreaming")
        cls.season = TvSeason.objects.create(show=cls.show, season_number=2, episode_count=2)
        cls.episodes = [
            TvEpisode.objects.create(season=cls.season, episode_number=n) for n in (1, 2)
        ]

    def test_the_note_says_the_day_the_season_was_finished(self):
        started = timezone.now() - timedelta(days=4)
        finished = timezone.now() - timedelta(days=1)
        set_watched(
            self.user,
            self.season,
            episodes_watched=self.episodes[:1],
            watched_date=started,
            rating=3.5,
        )

        TvWatch.objects.create(user=self.user, episode=self.episodes[1], watched_date=finished)
        watches_rewritten(carry_completion_up(self.user, self.episodes[1]))

        entry = logged_watch(self.season, self.user)
        latest = FediActivity.objects.filter(object_id=entry.ap_object_id).order_by("-id").first()
        # One note, rewritten in place — the same object a peer already holds,
        # so the correction reaches them as an Update rather than as a second
        # viewing of the same season.
        # Localised, which is the whole point of the field: the offset is what
        # tells a peer which day this was, and the row was read back from the
        # database on the way here, so it wears UTC by then.
        self.assertEqual(
            latest.payload["object"]["startTime"],
            timezone.localtime(finished).isoformat(),
        )
        self.assertEqual(FediActivity.objects.filter(object_id=entry.ap_object_id).count(), 1)


@override_settings(TIME_ZONE="Europe/Paris")
class MovingAViewingBackTests(TestCase):
    """A member who marked a season today, and meant a day a year ago."""

    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("carol", password="pwd")
        cls.show = TvShow.objects.create(tmdb_id=123249, title="My Dress-Up Darling")
        cls.season = TvSeason.objects.create(show=cls.show, season_number=1, episode_count=3)
        cls.episodes = [
            TvEpisode.objects.create(season=cls.season, episode_number=n) for n in (1, 2, 3)
        ]
        cls.today = timezone.now()
        cls.really = datetime(2025, 9, 21, tzinfo=UTC)

    def mark(self, when):
        return set_watched(
            self.user, self.season, episodes_watched=self.episodes, watched_date=when
        )

    def test_an_earlier_day_set_on_the_season_is_the_one_that_stays(self):
        self.mark(self.today)

        self.mark(self.really)

        self.assertEqual(logged_watch(self.season, self.user).watched_date, self.really)

    def test_the_episodes_it_swept_in_go_back_with_it(self):
        self.mark(self.today)

        self.mark(self.really)

        days = set(
            TvWatch.objects.filter(user=self.user, episode__in=self.episodes).values_list(
                "watched_date", flat=True
            )
        )
        self.assertEqual(days, {self.really})

    def assert_all_on(self, day):
        self.assertEqual(logged_watch(self.season, self.user).watched_date, day)
        days = set(
            TvWatch.objects.filter(user=self.user, episode__in=self.episodes).values_list(
                "watched_date", flat=True
            )
        )
        self.assertEqual(days, {day})

    def test_episodes_ticked_before_the_season_was_marked_go_back_with_it(self):
        # An import ticks them on its own day; marking the season then takes
        # them in, and they answer to it from there on.
        tick_episodes(self.user, self.episodes, self.today - timedelta(days=10))
        self.mark(self.today)

        self.mark(self.really)

        self.assert_all_on(self.really)

    def test_episodes_left_by_a_deleted_viewing_go_back_with_the_next_one(self):
        self.mark(self.today - timedelta(days=10))
        logged_watch(self.season, self.user).delete()
        self.mark(self.today)

        self.mark(self.really)

        self.assert_all_on(self.really)

    def test_an_episode_watched_in_its_own_right_is_left_where_it_is(self):
        """The one case the correction must not touch, and the one that must still carry."""
        self.mark(self.today)
        alone = TvWatch.objects.get(user=self.user, episode=self.episodes[2])
        rewritten(alone, rating=5.0)

        self.mark(self.really)

        alone.refresh_from_db()
        self.assertEqual(alone.watched_date, self.today)

    def test_a_season_finished_episode_by_episode_still_moves_forward(self):
        """What carry_completion_up is for, and what this must not have broken."""
        started = self.today - timedelta(days=30)
        set_watched(
            self.user, self.season, episodes_watched=self.episodes[:1], watched_date=started
        )
        for episode in self.episodes[1:]:
            quick_watch(self.user, episode)

        self.assertGreater(logged_watch(self.season, self.user).watched_date, started)


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
    TIME_ZONE="Europe/Paris",
)
class MovingASeasonOverAnEpisodeThatSpokeTests(TestCase):
    """A swept episode given an audience of its own, and the season moved back above it."""

    @classmethod
    def setUpTestData(cls):
        cls.user = a_member("dana", default_visibility="public")
        show = TvShow.objects.create(tmdb_id=95396, title="Severance")
        cls.season = TvSeason.objects.create(show=show, season_number=1, episode_count=2)
        cls.episodes = [
            TvEpisode.objects.create(season=cls.season, episode_number=n) for n in (1, 2)
        ]

    def setUp(self):
        delivery = patch("fedi.tasks.deliver_activity.delay")
        delivery.start()
        self.addCleanup(delivery.stop)
        set_watched(
            self.user, self.season, episodes_watched=self.episodes, watched_date=timezone.now()
        )
        self.spoke = TvWatch.objects.get(user=self.user, episode=self.episodes[0])
        rewritten(self.spoke, visibility="followers")
        self.assertIsNotNone(self.spoke.activity_id)

    def test_its_note_moves_to_the_day_the_season_now_says(self):
        really = datetime(2025, 9, 21, 20, 0, tzinfo=UTC)

        set_watched(self.user, self.season, episodes_watched=self.episodes, watched_date=really)

        self.spoke.refresh_from_db()
        self.assertEqual(self.spoke.watched_date, really)
        note = FediActivity.objects.get(pk=self.spoke.activity_id).payload["object"]
        self.assertEqual(note["startTime"], "2025-09-21T22:00:00+02:00")

    def test_a_note_the_member_took_down_is_moved_and_not_published_again(self):
        FediActivity.objects.filter(pk=self.spoke.activity_id).update(deleted_at=timezone.now())
        before = FediActivity.objects.count()
        really = datetime(2025, 9, 21, 20, 0, tzinfo=UTC)

        set_watched(self.user, self.season, episodes_watched=self.episodes, watched_date=really)

        self.spoke.refresh_from_db()
        self.assertEqual(self.spoke.watched_date, really)
        self.assertEqual(FediActivity.objects.count(), before)
        self.assertIsNotNone(FediActivity.objects.get(pk=self.spoke.activity_id).deleted_at)

    def test_an_episode_dated_by_hand_keeps_its_day(self):
        by_hand = TvWatch.objects.get(user=self.user, episode=self.episodes[1])
        self.client.force_login(self.user)
        self.client.post(
            reverse("tv_edit_watch", args=[by_hand.id]),
            {"watched_date": "2025-10-05", "visibility": "public"},
        )
        by_hand.refresh_from_db()
        typed = by_hand.watched_date

        set_watched(
            self.user,
            self.season,
            episodes_watched=self.episodes,
            watched_date=datetime(2025, 9, 21, 20, 0, tzinfo=UTC),
        )

        by_hand.refresh_from_db()
        self.assertEqual(by_hand.watched_date, typed)

    def test_a_season_redated_from_its_own_edit_form_takes_its_episodes_along(self):
        season_watch = logged_watch(self.season, self.user)
        self.client.force_login(self.user)

        self.client.post(
            reverse("tv_edit_watch", args=[season_watch.id]),
            {"watched_date": "2025-09-21", "visibility": "public"},
        )

        bare = TvWatch.objects.get(user=self.user, episode=self.episodes[1])
        self.assertEqual(timezone.localtime(bare.watched_date).date(), date(2025, 9, 21))
        self.spoke.refresh_from_db()
        self.assertEqual(timezone.localtime(self.spoke.watched_date).date(), date(2025, 9, 21))


class FillingInTests(TestCase):
    """What an import and a media server's rating event may and may not touch."""

    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("alice", password="pwd")
        cls.show = TvShow.objects.create(tmdb_id=1396, title="Grand Blue Dreaming")
        cls.season = TvSeason.objects.create(show=cls.show, season_number=1, episode_count=2)
        cls.episodes = [
            TvEpisode.objects.create(season=cls.season, episode_number=n) for n in (1, 2)
        ]

    def test_a_grade_alone_lands_on_an_episode_which_holds_no_standing(self):
        tick_episodes(self.user, self.episodes[:1])

        watch = set_watched(self.user, self.episodes[0], rating=4.0, fill_only=True)

        self.assertEqual(watch.rating, 4.0)

    def test_a_count_is_recounted_when_more_ticks_arrive(self):
        tick_episodes(self.user, self.episodes[:1])

        set_watched(self.user, self.season, episodes_watched=self.episodes, fill_only=True)

        standing = TvProgress.objects.get(user=self.user, season=self.season)
        self.assertEqual(standing.state, TvProgress.WATCHED)
        self.assertTrue(standing.derived)

    def test_a_watching_typed_on_the_series_turns_watched_once_ticks_finish_it(self):
        typed = TvProgress.objects.create(user=self.user, show=self.show, state=TvProgress.WATCHING)
        tick_episodes(self.user, self.episodes)

        set_watched(self.user, self.season, rating=4.0, fill_only=True)

        typed.refresh_from_db()
        self.assertEqual(typed.state, TvProgress.WATCHED)

    def test_a_dropped_typed_on_a_season_stays_through_a_grade(self):
        typed = TvProgress.objects.create(
            user=self.user, season=self.season, state=TvProgress.DROPPED
        )
        tick_episodes(self.user, self.episodes[:1], timezone.now() - timedelta(days=30))

        set_watched(self.user, self.show, rating=4.0, fill_only=True)

        typed.refresh_from_db()
        self.assertEqual((typed.state, typed.removed_at), (TvProgress.DROPPED, None))

    def test_ticks_report_only_what_they_added(self):
        self.assertEqual(tick_episodes(self.user, self.episodes[:1]), self.episodes[:1])
        self.assertEqual(tick_episodes(self.user, self.episodes), self.episodes[1:])

    def test_a_viewing_narrower_than_its_ticks_counts_the_series_as_its_ticks_do(self):
        typed = TvProgress.objects.create(user=self.user, show=self.show, state=TvProgress.WATCHING)
        tick_episodes(self.user, self.episodes)
        TvWatch.objects.create(
            user=self.user,
            season=self.season,
            watched_date=timezone.now(),
            visibility=Visibility.DIRECT,
        )

        set_watched(self.user, self.season, episodes_watched=self.episodes, fill_only=True)

        typed.refresh_from_db()
        self.assertEqual(typed.state, TvProgress.WATCHED)
