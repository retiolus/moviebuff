"""Reading a member's shelves as a calendar of what is coming."""

import datetime

from django.contrib.auth.models import User
from django.test import RequestFactory, SimpleTestCase, TestCase
from django.utils import timezone, translation

from moviebuff.calendar import (
    AGENDA,
    AUTO,
    MONTH,
    MONTH_CELL_PILLS,
    entries,
    month_days,
    month_grid,
    reading,
    window,
)
from moviebuff.calendar_choices import BROADCAST, DEFAULT_RELEASES, DEFAULT_SHELVES
from moviebuff.shelves import WATCHED, WATCHING, WATCHLIST
from movies.models import Movie, MovieRelease, Watched, Watchlist
from tv.models import TvEpisode, TvProgress, TvSeason, TvShow, TvWatchlist

TODAY = datetime.date(2026, 9, 6)


SAVED = (DEFAULT_RELEASES, DEFAULT_SHELVES)


def a_reading(**asked):
    request = RequestFactory().get("/", asked)
    return reading(request, TODAY, SAVED)


def picking(*, release=DEFAULT_RELEASES, shelf=DEFAULT_SHELVES):
    """What the page's toggles send."""
    return {"picked": "1", "release": list(release), "shelf": list(shelf)}


class ReadingTheAddressTests(SimpleTestCase):
    def test_it_names_no_shape_and_reads_the_saved_choices(self):
        how = a_reading()

        self.assertEqual(how["view"], AUTO)
        self.assertEqual((how["releases"], how["shelves"]), SAVED)
        self.assertFalse(how["differs"])
        self.assertEqual(how["carried"], "")

    def test_naming_no_shape_draws_both_for_the_width_to_pick(self):
        how = a_reading()

        self.assertTrue(how["shows_agenda"])
        self.assertTrue(how["shows_month"])

    def test_the_agenda_asked_for_is_the_only_shape_drawn(self):
        how = a_reading(view=AGENDA)

        self.assertEqual(how["view"], AGENDA)
        self.assertTrue(how["shows_agenda"])
        self.assertFalse(how["shows_month"])

    def test_the_month_asked_for_leaves_the_width_to_decide(self):
        """A phone reads the calendar as the agenda: the month is a desk's view only."""
        how = a_reading(view=MONTH)

        self.assertEqual(how["view"], AUTO)
        self.assertTrue(how["shows_month"])
        self.assertTrue(how["shows_agenda"])

    def test_a_view_nobody_minted_leaves_the_width_to_decide(self):
        self.assertEqual(a_reading(view="spiral")["view"], AUTO)

    def test_a_choice_nobody_offers_is_dropped_and_the_rest_kept(self):
        how = a_reading(picked="1", release=["vinyl", "cinema"], shelf=["watched", "dropped"])

        self.assertEqual((how["releases"], how["shelves"]), (("cinema",), (WATCHED,)))

    def test_the_choices_come_back_in_one_order_however_they_were_asked(self):
        how = a_reading(**picking(shelf=[WATCHED, WATCHLIST]))

        self.assertEqual(how["shelves"], (WATCHLIST, WATCHED))

    def test_a_pick_is_carried_along_only_while_it_differs_from_the_saved_one(self):
        self.assertEqual(a_reading(**picking())["carried"], "")

        how = a_reading(**picking(shelf=[WATCHED]))

        self.assertTrue(how["differs"])
        self.assertTrue(how["carried"].startswith("&picked=1&release=cinema"))
        self.assertTrue(how["carried"].endswith("&shelf=watched"))

    def test_an_address_that_picks_nothing_holds_nothing(self):
        how = a_reading(picked="1")

        self.assertEqual((how["releases"], how["shelves"]), ((), ()))

    def test_a_month_nobody_minted_falls_back_to_this_one(self):
        for asked in ("", "banana", "2026-13", "0900-01"):
            with self.subTest(month=asked):
                self.assertEqual(a_reading(month=asked)["month"], datetime.date(2026, 9, 1))

    def test_the_months_either_side_cross_a_year(self):
        how = a_reading(view="month", month="2026-01")

        self.assertEqual(how["previous_month"], datetime.date(2025, 12, 1))
        self.assertEqual(how["next_month"], datetime.date(2026, 2, 1))


class MonthDaysTests(SimpleTestCase):
    def test_the_grid_holds_whole_weeks(self):
        days = month_days(datetime.date(2026, 9, 1))

        self.assertEqual(len(days) % 7, 0)
        self.assertIn(datetime.date(2026, 9, 1), days)
        self.assertIn(datetime.date(2026, 9, 30), days)

    def test_the_week_starts_where_the_language_starts_it(self):
        # Python numbers a week from Monday, Django's FIRST_DAY_OF_WEEK from Sunday.
        with translation.override("fr"):
            self.assertEqual(month_days(datetime.date(2026, 9, 1))[0].weekday(), 0)
        with translation.override("en"):
            self.assertEqual(month_days(datetime.date(2026, 9, 1))[0].weekday(), 6)


class FilmEntriesTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(username="alice", password="pw")
        cls.movie = Movie.objects.create(
            tmdb_id=1,
            title="Dune: Part Three",
            overview="",
            release_date=datetime.date(2026, 9, 18),
            digital_release_date=datetime.date(2026, 12, 1),
        )

    def _found(self, **asked):
        return entries(self.user, how=a_reading(**asked), country="FR")

    def test_a_film_on_the_watchlist_still_to_come_is_there_by_default(self):
        Watchlist.objects.create(user=self.user, movie=self.movie)

        found = self._found()

        self.assertEqual(
            [(entry["release"], entry["day"]) for entry in found],
            [
                (MovieRelease.CINEMA, datetime.date(2026, 9, 18)),
                (MovieRelease.DIGITAL, datetime.date(2026, 12, 1)),
            ],
        )

    def test_each_kind_of_release_is_its_own_line(self):
        Watchlist.objects.create(user=self.user, movie=self.movie)

        self.assertEqual(len({entry["key"] for entry in self._found()}), 2)

    def test_a_film_that_already_opened_leaves_the_watchlist_s_calendar(self):
        self.movie.release_date = datetime.date(2026, 9, 1)
        self.movie.save()
        Watchlist.objects.create(user=self.user, movie=self.movie)

        self.assertNotIn(MovieRelease.CINEMA, [e["release"] for e in self._found()])

    def test_a_kind_of_release_left_out_takes_its_lines_with_it(self):
        Watchlist.objects.create(user=self.user, movie=self.movie)

        found = self._found(**picking(release=[MovieRelease.DIGITAL]))

        self.assertEqual([entry["release"] for entry in found], [MovieRelease.DIGITAL])

    def test_nothing_watched_is_shown_until_it_is_asked_for(self):
        Watched.objects.create(
            user=self.user,
            movie=self.movie,
            watched_date=timezone.make_aware(datetime.datetime(2026, 9, 2, 20, 0)),
        )

        self.assertEqual(self._found(), [])
        self.assertTrue(self._found(**picking(shelf=[WATCHED])))

    def test_a_date_for_the_reader_country_outranks_the_worldwide_one(self):
        Watchlist.objects.create(user=self.user, movie=self.movie)
        MovieRelease.objects.create(
            movie=self.movie,
            country="FR",
            kind=MovieRelease.CINEMA,
            day=datetime.date(2026, 9, 24),
        )

        found = self._found()

        cinema = [e for e in found if e["release"] == MovieRelease.CINEMA]
        self.assertEqual([e["day"] for e in cinema], [datetime.date(2026, 9, 24)])
        self.assertEqual(cinema[0]["flag"], "🇫🇷")

    def test_a_country_date_outside_the_window_still_silences_the_worldwide_one(self):
        # The film is dated for France; absent from this window is not "nothing known here".
        Watchlist.objects.create(user=self.user, movie=self.movie)
        MovieRelease.objects.create(
            movie=self.movie,
            country="FR",
            kind=MovieRelease.CINEMA,
            day=datetime.date(2030, 1, 1),
        )

        self.assertEqual(self._found(), [])

    def test_a_worldwide_date_is_drawn_without_a_flag(self):
        Watchlist.objects.create(user=self.user, movie=self.movie)

        self.assertEqual({entry["flag"] for entry in self._found()}, {""})

    def test_a_streaming_line_names_the_service_carrying_it(self):
        self.movie.watch_providers = {"FR": ["Netflix"]}
        self.movie.save()
        Watchlist.objects.create(user=self.user, movie=self.movie)
        MovieRelease.objects.create(
            movie=self.movie,
            country="FR",
            kind=MovieRelease.DIGITAL,
            day=datetime.date(2026, 12, 1),
        )

        streaming = [e for e in self._found() if e["release"] == MovieRelease.DIGITAL]
        self.assertEqual(streaming[0]["where"], "Netflix")


class EpisodeEntriesTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(username="alice", password="pw")
        cls.show = TvShow.objects.create(
            tmdb_id=9, title="Severance", networks=["Apple TV+"], first_air_date=TODAY
        )
        cls.season = TvSeason.objects.create(show=cls.show, season_number=3)

    def _found(self, **asked):
        return entries(self.user, how=a_reading(**asked), country="FR")

    def test_a_series_under_way_brings_its_coming_episodes_by_default(self):
        TvProgress.objects.create(user=self.user, show=self.show, state=TvProgress.WATCHING)
        TvEpisode.objects.create(
            season=self.season, episode_number=2, name="Two", air_date=datetime.date(2026, 9, 18)
        )

        found = self._found()

        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["title"], "Severance")
        self.assertEqual(found[0]["detail"], "S03E02")
        self.assertEqual(found[0]["shelf"], WATCHING)
        self.assertEqual(found[0]["release"], BROADCAST)
        self.assertEqual(self._found(**picking(release=[MovieRelease.CINEMA])), [])

    def test_an_episode_with_no_air_date_has_no_day_to_sit_on(self):
        TvProgress.objects.create(user=self.user, show=self.show, state=TvProgress.WATCHING)
        TvEpisode.objects.create(season=self.season, episode_number=2, air_date=None)

        self.assertEqual(self._found(), [])

    def test_a_series_nobody_opened_a_season_of_still_says_something_is_coming(self):
        # No episode row exists until somebody opens a season.
        self.show.next_air_date = datetime.date(2026, 9, 18)
        self.show.save()
        TvProgress.objects.create(user=self.user, show=self.show, state=TvProgress.WATCHING)

        found = self._found()

        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["detail"], "")

    def test_the_stand_in_gives_way_to_the_episode_it_stood_in_for(self):
        self.show.next_air_date = datetime.date(2026, 9, 18)
        self.show.save()
        TvProgress.objects.create(user=self.user, show=self.show, state=TvProgress.WATCHING)
        TvEpisode.objects.create(
            season=self.season, episode_number=2, air_date=datetime.date(2026, 9, 18)
        )

        found = self._found()

        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["detail"], "S03E02")

    def test_specials_are_left_out_unless_the_member_counts_them(self):
        specials = TvSeason.objects.create(show=self.show, season_number=0)
        TvProgress.objects.create(user=self.user, show=self.show, state=TvProgress.WATCHING)
        TvEpisode.objects.create(
            season=specials, episode_number=1, air_date=datetime.date(2026, 9, 18)
        )

        self.assertEqual(self._found(), [])

        self.user.userprofile.progress_includes_specials = True
        self.user.userprofile.save()
        self.assertEqual(len(self._found()), 1)

    def test_a_series_on_two_shelves_is_badged_with_the_strongest(self):
        # Progress and intention are independent axes; a calendar has one badge to give.
        TvProgress.objects.create(user=self.user, show=self.show, state=TvProgress.WATCHING)
        TvWatchlist.objects.create(user=self.user, show=self.show)
        TvEpisode.objects.create(
            season=self.season, episode_number=2, air_date=datetime.date(2026, 9, 18)
        )

        found = self._found()

        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["shelf"], WATCHING)

    def test_a_broadcast_names_the_network_when_nothing_streams_it(self):
        TvProgress.objects.create(user=self.user, show=self.show, state=TvProgress.WATCHING)
        TvEpisode.objects.create(
            season=self.season, episode_number=2, air_date=datetime.date(2026, 9, 18)
        )

        self.assertEqual(self._found()[0]["where"], "Apple TV+")

    def test_a_series_only_on_the_watchlist_is_there_until_the_watchlist_is_left_out(self):
        TvWatchlist.objects.create(user=self.user, show=self.show)
        TvEpisode.objects.create(
            season=self.season, episode_number=2, air_date=datetime.date(2026, 9, 18)
        )

        self.assertEqual(self._found()[0]["shelf"], WATCHLIST)
        self.assertEqual(self._found(**picking(shelf=[WATCHING])), [])


class MonthGridTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(username="alice", password="pw")

    def test_a_day_holding_more_than_it_can_name_says_how_many_more(self):
        show = TvShow.objects.create(tmdb_id=9, title="Severance")
        season = TvSeason.objects.create(show=show, season_number=1)
        TvProgress.objects.create(user=self.user, show=show, state=TvProgress.WATCHING)
        for number in range(MONTH_CELL_PILLS + 2):
            TvEpisode.objects.create(
                season=season, episode_number=number + 1, air_date=datetime.date(2026, 9, 18)
            )
        how = a_reading(view="month")

        grid = month_grid(entries(self.user, how=how, country="FR"), how)

        crowded = next(
            day
            for week in grid["weeks"]
            for day in week
            if day["day"] == datetime.date(2026, 9, 18)
        )
        self.assertEqual(len(crowded["entries"]), MONTH_CELL_PILLS)
        self.assertEqual(crowded["more"], 2)

    def test_the_grid_marks_today_and_the_days_outside_the_month(self):
        how = a_reading(view="month")

        grid = month_grid([], how)

        days = [day for week in grid["weeks"] for day in week]
        self.assertEqual([day["day"] for day in days if day["today"]], [TODAY])
        self.assertTrue(any(not day["in_month"] for day in days))
        self.assertEqual(len(grid["heads"]), 7)

    def test_the_grid_and_the_agenda_ask_for_different_windows(self):
        # The agenda is anchored on today and rolls; sharing the month's window would shorten it on
        # the 28th.
        movie = Movie.objects.create(
            tmdb_id=1, title="Later", overview="", release_date=datetime.date(2026, 11, 20)
        )
        Watchlist.objects.create(user=self.user, movie=movie)

        how = a_reading()
        self.assertTrue(entries(self.user, how=how, country="FR"))
        grid_ends = window(how, view=MONTH)[1]
        agenda_ends = window(how, view=AGENDA)[1]
        self.assertLess(grid_ends, datetime.date(2026, 11, 20))
        self.assertGreater(agenda_ends, datetime.date(2026, 11, 20))
