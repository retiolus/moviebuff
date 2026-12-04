"""An import follows the entry rules a member's own gestures follow on the site."""

import datetime
from unittest.mock import Mock, patch

from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.utils import timezone

from imports import services
from imports.matching import Match
from imports.models import ImportItem, ImportJob
from imports.tests.test_services import letterboxd_zip
from moviebuff.viewing_dates import Precision
from moviebuff.viewings import Held
from movies.entries import remove_viewing
from movies.models import Watched, Watchlist
from movies.tests.factories import logged
from movies.tests.test_logging import complete_movie
from tv.models import TvEpisode, TvSeason, TvShow, TvWatch, TvWatchlist, TvWatchRemoval
from tv.services.removals import remove_viewing as remove_tv_viewing

AN_EVENING = datetime.datetime(2021, 10, 29, 21, tzinfo=datetime.UTC)
A_REWATCH = datetime.datetime(2023, 2, 2, 21, tzinfo=datetime.UTC)


def day_of(entry):
    return timezone.localdate(entry.watched_date) if entry.watched_date else None


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class FilmRulesTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user("member", password="pass-for-tests")
        cls.movie = complete_movie()
        cls.movie.refresh_from_db()

    def item(self, *, scanned=True, **fields):
        job = ImportJob.objects.create(user=self.user, source="letterboxd", total=1)
        fields.setdefault("shelf", "watched")
        item = ImportItem.objects.create(
            job=job,
            source_ref=fields.pop("source_ref", "heat::1995"),
            kind="movie",
            title="Heat",
            state=ImportItem.UNMATCHED,
            **fields,
        )
        if scanned:
            matcher = Mock()
            matcher.match.return_value = Match(movie=self.movie, certain=True)
            services.scan(job, matcher=matcher)
            item.refresh_from_db()
        return item

    def apply(self, item, *, ticked=None):
        if ticked is not None:
            ImportItem.objects.filter(pk=item.pk).update(selected=ticked)
        with patch("fedi.utils.enqueue_fanout") as fanout:
            with self.captureOnCommitCallbacks(execute=True):
                services.apply(item.job)
        item.refresh_from_db()
        return fanout

    def assert_held(self, item, why):
        self.assertEqual(item.held, why)
        self.assertEqual(item.state, ImportItem.DOUBTFUL)
        self.assertFalse(item.selected)
        self.assertEqual(item.note, str(Held(why).label))

    def test_a_film_not_out_yet_waits_unticked_and_is_never_written(self):
        self.movie.release_date = timezone.localdate() + datetime.timedelta(days=90)
        self.movie.save(update_fields=["release_date"])
        item = self.item(watched_date=datetime.date(2021, 10, 29))

        self.assert_held(item, Held.NOT_OUT)
        self.apply(item, ticked=True)

        self.assertFalse(Watched.all_viewings.filter(user=self.user).exists())
        self.assertEqual(item.state, ImportItem.UNCHANGED)

    def test_a_film_not_out_yet_may_still_go_on_the_watchlist(self):
        self.movie.release_date = timezone.localdate() + datetime.timedelta(days=90)
        self.movie.save(update_fields=["release_date"])
        item = self.item(shelf="watchlist")

        self.assertEqual(item.held, "")
        self.apply(item)

        self.assertEqual(Watchlist.objects.get(user=self.user).source, "letterboxd")

    def test_a_viewing_dated_on_a_day_still_to_come_waits(self):
        item = self.item(watched_date=timezone.localdate() + datetime.timedelta(days=2))

        self.assert_held(item, Held.TO_COME)
        self.apply(item, ticked=True)

        self.assertFalse(Watched.objects.filter(user=self.user).exists())

    def test_a_viewing_taken_back_by_hand_waits_whatever_its_source(self):
        entry = logged(self.user, self.movie, watched_date=AN_EVENING)
        remove_viewing(entry)

        item = self.item(watched_date=datetime.date(2021, 10, 29))

        self.assert_held(item, Held.TAKEN_BACK)
        self.apply(item)
        self.assertFalse(Watched.objects.filter(user=self.user).exists())

    def test_a_letterboxd_rewatch_taken_back_here_waits_though_the_first_viewing_stands(self):
        logged(self.user, self.movie, watched_date=AN_EVENING)
        remove_viewing(logged(self.user, self.movie, watched_date=A_REWATCH))
        diary = (
            "Date,Name,Year,Letterboxd URI,Rating,Rewatch,Tags,Watched Date\n"
            "2021-10-30,Heat,1995,a,,,,2021-10-29\n"
            "2023-02-03,Heat,1995,b,,Yes,,2023-02-02\n"
        )
        job = services.start(self.user, "letterboxd", letterboxd_zip(**{"diary.csv": diary}))
        matcher = Mock()
        matcher.match.return_value = Match(movie=self.movie, certain=True)
        services.scan(job, matcher=matcher)

        self.assert_held(job.items.get(), Held.TAKEN_BACK)

    def test_a_viewing_taken_back_and_ticked_again_is_put_back(self):
        entry = logged(self.user, self.movie, watched_date=AN_EVENING)
        remove_viewing(entry)
        item = self.item(watched_date=datetime.date(2021, 10, 29))

        self.apply(item, ticked=True)

        self.assertEqual(item.state, ImportItem.APPLIED)
        self.assertEqual(
            [day_of(row) for row in Watched.objects.filter(user=self.user)],
            [datetime.date(2021, 10, 29)],
        )

    def test_an_imported_film_taken_back_an_hour_later_is_imported_again_without_an_error(self):
        first = self.item(watched_date=datetime.date(2021, 10, 29))
        self.apply(first)
        entry = Watched.objects.get(user=self.user)
        Watched.objects.filter(pk=entry.pk).update(
            created_at=timezone.now() - datetime.timedelta(hours=2)
        )
        if entry.activity_id:
            entry.activity.__class__.objects.filter(pk=entry.activity_id).update(
                created_at=timezone.now() - datetime.timedelta(hours=2)
            )
        entry.refresh_from_db()
        remove_viewing(entry)

        again = self.item(watched_date=datetime.date(2021, 10, 29))
        self.assert_held(again, Held.TAKEN_BACK)
        self.apply(again, ticked=True)

        self.assertEqual(again.state, ImportItem.APPLIED, again.outcome)
        self.assertEqual(Watched.objects.filter(user=self.user).count(), 1)

    def test_a_viewing_of_another_day_than_the_one_taken_back_is_not_held(self):
        remove_viewing(logged(self.user, self.movie, watched_date=AN_EVENING))

        item = self.item(watched_date=datetime.date(2022, 1, 5))

        self.assertEqual(item.held, "")
        self.assertTrue(item.selected)

    def test_an_undated_viewing_here_takes_the_day_the_import_gives(self):
        logged(self.user, self.movie, watched_date=None, watched_precision=Precision.UNKNOWN)

        self.apply(self.item(watched_date=datetime.date(2021, 10, 29)))

        rows = Watched.objects.filter(user=self.user)
        self.assertEqual([day_of(row) for row in rows], [datetime.date(2021, 10, 29)])

    def test_a_viewing_imported_before_the_first_here_becomes_the_first_and_takes_the_grade(self):
        here = logged(
            self.user, self.movie, watched_date=timezone.now(), rating=4.0, review="Again."
        )

        fanout = self.apply(self.item(viewings=[["d1", "2015-03-01"]]))

        first = Watched.objects.filter(user=self.user).order_by("watched_date").first()
        here.refresh_from_db()
        self.assertEqual(day_of(first), datetime.date(2015, 3, 1))
        self.assertEqual((first.rating, first.review), (4.0, "Again."))
        self.assertEqual((here.rating, here.review), (None, ""))
        fanout.assert_not_called()

    def test_a_rewatch_an_import_brings_is_added_and_never_sent(self):
        logged(self.user, self.movie, watched_date=AN_EVENING)

        fanout = self.apply(self.item(viewings=[["d1", "2023-02-02"]]))

        self.assertEqual(Watched.objects.filter(user=self.user).count(), 2)
        fanout.assert_not_called()

    def test_a_grade_an_import_fills_in_on_a_post_that_was_sent_is_not_sent_again(self):
        entry = logged(self.user, self.movie, watched_date=timezone.now())
        self.assertFalse(entry.activity.backfilled)

        fanout = self.apply(self.item(rating=4.5, review="Taut."))

        entry.refresh_from_db()
        self.assertEqual((entry.rating, entry.review), (4.5, "Taut."))
        fanout.assert_not_called()

    def test_a_grade_an_import_brings_never_replaces_the_one_given_here(self):
        entry = logged(self.user, self.movie, watched_date=timezone.now(), rating=2.0)

        self.apply(self.item(rating=4.5))

        entry.refresh_from_db()
        self.assertEqual(entry.rating, 2.0)

    def test_a_doubtful_match_held_back_keeps_both_reasons(self):
        remove_viewing(logged(self.user, self.movie, watched_date=AN_EVENING))
        job = ImportJob.objects.create(user=self.user, source="letterboxd", total=1)
        item = ImportItem.objects.create(
            job=job,
            source_ref="heat::1995",
            kind="movie",
            title="Heat",
            shelf="watched",
            watched_date=datetime.date(2021, 10, 29),
            state=ImportItem.UNMATCHED,
        )
        matcher = Mock()
        matcher.match.return_value = Match(movie=self.movie, note="Two titles match.")

        services.scan(job, matcher=matcher)

        item.refresh_from_db()
        self.assertIn("Two titles match.", item.note)
        self.assertIn(str(Held.TAKEN_BACK.label), item.note)

    def test_a_rating_of_a_film_already_logged_fills_it_in_and_is_not_held(self):
        entry = logged(self.user, self.movie, watched_date=AN_EVENING)
        item = self.item(shelf="", rating=4.0)

        self.assertEqual(item.held, "")
        self.apply(item)

        entry.refresh_from_db()
        self.assertEqual(entry.rating, 4.0)

    def test_a_rating_of_a_film_not_out_yet_is_held_as_not_out(self):
        self.movie.release_date = timezone.localdate() + datetime.timedelta(days=90)
        self.movie.save(update_fields=["release_date"])

        self.assertEqual(self.item(shelf="", rating=4.0).held, Held.NOT_OUT)

    def test_a_rating_with_no_viewing_waits_and_ticked_logs_an_undated_viewing(self):
        item = self.item(shelf="", rating=4.0)

        self.assert_held(item, Held.GRADE_ONLY)
        fanout = self.apply(item, ticked=True)

        entry = Watched.objects.get(user=self.user)
        self.assertEqual((entry.rating, entry.watched_date), (4.0, None))
        fanout.assert_not_called()


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class SeriesRulesTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user("member", password="pass-for-tests")
        cls.show = TvShow.objects.create(tmdb_id=95479, title="Jujutsu Kaisen")
        cls.season = TvSeason.objects.create(
            show=cls.show, season_number=1, episode_count=3, air_date=datetime.date(2020, 10, 3)
        )
        cls.episodes = [
            TvEpisode.objects.create(
                season=cls.season,
                episode_number=number,
                name=f"E{number}",
                air_date=datetime.date(2020, 10, number + 2),
            )
            for number in (1, 2, 3)
        ]

    def item(self, **fields):
        job = ImportJob.objects.create(user=self.user, source="mal", total=1)
        fields.setdefault("shelf", "watched")
        season = fields.pop("season", self.season)
        item = ImportItem.objects.create(
            job=job,
            source_ref=fields.pop("source_ref", "40748"),
            kind="tv",
            title="Jujutsu Kaisen",
            state=ImportItem.UNMATCHED,
            **fields,
        )
        matcher = Mock()
        matcher.match.return_value = Match(show=self.show, season=season, certain=True)
        services.scan(job, matcher=matcher)
        item.refresh_from_db()
        return item

    def apply(self, item, *, ticked=None):
        if ticked is not None:
            ImportItem.objects.filter(pk=item.pk).update(selected=ticked)
        with patch("fedi.utils.enqueue_fanout") as fanout:
            with self.captureOnCommitCallbacks(execute=True):
                services.apply(item.job)
        item.refresh_from_db()
        return fanout

    def test_every_entry_a_series_import_writes_carries_its_source(self):
        self.apply(self.item(episodes_watched=3, episodes_total=3, rating=4.0))

        sources = set(TvWatch.objects.filter(user=self.user).values_list("source", flat=True))
        self.assertEqual(sources, {"mal"})

    def test_a_series_put_on_the_watchlist_by_an_import_carries_its_source(self):
        self.apply(self.item(shelf="watchlist", season=None))

        self.assertEqual(TvWatchlist.objects.get(user=self.user).source, "mal")

    def test_a_season_not_out_yet_waits_unticked(self):
        self.season.air_date = timezone.localdate() + datetime.timedelta(days=10)
        self.season.save(update_fields=["air_date"])

        item = self.item(episodes_watched=3)

        self.assertEqual(item.held, Held.NOT_OUT)
        self.assertFalse(item.selected)

    def test_an_episode_still_to_air_is_never_ticked(self):
        TvEpisode.objects.filter(pk=self.episodes[2].pk).update(
            air_date=timezone.localdate() + datetime.timedelta(days=7)
        )

        self.apply(self.item(episodes_watched=3, shelf="watching"))

        ticked = TvWatch.objects.filter(user=self.user, episode__isnull=False)
        self.assertEqual(ticked.count(), 2)

    def test_an_episode_taken_back_waits_and_ticked_comes_back(self):
        self.apply(self.item(episodes_watched=3, shelf="watching", source_ref="first"))
        tick = TvWatch.objects.get(user=self.user, episode=self.episodes[1])
        remove_tv_viewing(tick)
        self.assertTrue(TvWatchRemoval.objects.filter(user=self.user).exists())

        again = self.item(episodes_watched=3, shelf="watching", source_ref="again")
        self.assertEqual(again.held, Held.TAKEN_BACK)
        self.apply(again, ticked=True)

        self.assertTrue(TvWatch.objects.filter(user=self.user, episode=self.episodes[1]).exists())

    def test_a_grade_filled_in_on_a_season_whose_post_was_sent_is_not_sent_again(self):
        self.apply(self.item(episodes_watched=3, source_ref="first"))
        watch = TvWatch.objects.get(user=self.user, season=self.season)
        if watch.activity_id:
            watch.activity.__class__.objects.filter(pk=watch.activity_id).update(backfilled=False)

        fanout = self.apply(self.item(episodes_watched=3, rating=4.5, source_ref="graded"))

        watch.refresh_from_db()
        self.assertEqual(watch.rating, 4.5)
        fanout.assert_not_called()

    def test_a_series_rated_and_never_seen_waits_and_ticked_ticks_nothing(self):
        item = self.item(shelf="", season=None, rating=4.0)

        self.assertEqual(item.held, Held.GRADE_ONLY)
        fanout = self.apply(item, ticked=True)

        watch = TvWatch.objects.get(user=self.user, show=self.show)
        self.assertEqual((watch.rating, watch.watched_date, watch.source), (4.0, None, "mal"))
        self.assertFalse(TvWatch.objects.filter(user=self.user, episode__isnull=False).exists())
        fanout.assert_not_called()

    def test_a_series_rated_with_episodes_seen_is_not_held(self):
        self.apply(self.item(episodes_watched=2, shelf="watching", source_ref="first"))

        self.assertEqual(self.item(shelf="", season=None, rating=4.0, source_ref="r").held, "")
