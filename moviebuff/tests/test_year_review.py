"""What a member's year counts, and what it leaves out."""

import datetime
import json

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from fedi.audience import OPEN_VISIBILITIES, Visibility
from fedi.services.blocks import block
from moviebuff import year_charts
from moviebuff.viewing_dates import Precision
from moviebuff.year_against import against_others, others_for
from moviebuff.year_facts import Facts, gather, revive, snapshot
from moviebuff.year_page import draw, offered_years, wall_size
from moviebuff.year_review import (
    best_rated,
    caught_up,
    days_watched,
    favourite_weekday,
    finished_shows,
    genres,
    graded,
    longest_run,
    most_seen_people,
    read_year,
    series,
    titles_by_day,
    totals,
    undated,
    years_logged,
)
from moviebuff.year_titles import extremes, grade_rows
from moviebuff.year_world import countries, languages
from movies.models import Movie, Watched, Watchlist
from notifications.tests.harness import a_member
from people.models import Credit, Person
from tv.models import TvEpisode, TvProgress, TvSeason, TvShow, TvWatch


def compare(user, rows):
    return against_others(rows, others_for(user, rows))


def at(year, month=1, day=1):
    return timezone.make_aware(datetime.datetime(year, month, day, 20))


class YearCountsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user(username="ana", password="pwd")
        cls.other = get_user_model().objects.create_user(username="ben", password="pwd")
        cls.old = Movie.objects.create(title="Old friend", runtime="100", genres=["Drama"])
        cls.new = Movie.objects.create(title="New one", runtime="120", genres=["Animation"])
        cls.hidden = Movie.objects.create(title="Hidden", genres=["Comedy"])

    def watch(self, movie, when, **extra):
        return Watched.objects.create(user=self.user, movie=movie, watched_date=when, **extra)

    def test_a_film_counts_in_every_year_it_was_seen_and_once_in_each(self):
        self.watch(self.old, at(2020))
        self.watch(self.old, at(2026, 3))
        self.watch(self.old, at(2026, 8))
        self.watch(self.new, at(2026, 4))
        films = [movie for movie, _ in read_year(self.user, 2026).films]
        self.assertEqual(films, [self.old, self.new])
        self.assertEqual([m for m, _ in read_year(self.user, 2020).films], [self.old])

    def test_the_grade_kept_is_the_title_s_one_grade(self):
        self.watch(self.new, at(2026, 2), rating=3)
        self.watch(self.new, at(2026, 9))
        ((_, viewing),) = read_year(self.user, 2026).films
        self.assertEqual(viewing.rating, 3)
        self.assertEqual(viewing.month, 2)

    def test_a_rewatch_carries_the_grade_given_on_the_first_viewing(self):
        self.watch(self.old, at(2020), rating=4)
        self.watch(self.old, at(2026, 3))
        ((_, viewing),) = read_year(self.user, 2026).films
        self.assertEqual(viewing.rating, 4)

    def test_an_undated_viewing_is_in_no_year_and_is_counted_apart(self):
        self.watch(self.new, None, watched_precision=Precision.UNKNOWN)
        self.assertEqual(years_logged(self.user), [])
        self.assertEqual(undated(self.user), 1)

    def test_a_viewing_dated_to_the_month_counts_but_has_no_day(self):
        self.watch(self.new, at(2026, 5), watched_precision=Precision.MONTH)
        read = read_year(self.user, 2026)
        self.assertEqual(totals(read)["films"], 1)
        self.assertEqual(days_watched(read), {})
        # A day given within that month, or within a year, is the one the year keeps.
        self.watch(self.new, at(2026, 7, 12))
        self.assertEqual(days_watched(read_year(self.user, 2026)), {})
        self.watch(self.new, at(2026, 5, 20))
        self.watch(self.old, at(2026), watched_precision=Precision.YEAR)
        self.watch(self.old, at(2026, 9, 3))
        read = read_year(self.user, 2026)
        self.assertEqual(totals(read)["films"], 2)
        self.assertEqual(
            days_watched(read), {datetime.date(2026, 5, 20): 1, datetime.date(2026, 9, 3): 1}
        )

    def test_a_reader_kept_to_open_entries_does_not_see_the_private_ones(self):
        self.watch(self.new, at(2026, 1, 3))
        self.watch(self.hidden, at(2026, 1, 4), visibility=Visibility.DIRECT)
        films = read_year(self.user, 2026, OPEN_VISIBILITIES).films
        self.assertEqual([movie for movie, _ in films], [self.new])

    def test_the_hours_add_films_and_episodes_and_say_whole_days(self):
        self.watch(self.old, at(2026, 1, 2))
        self.watch(self.new, at(2026, 1, 3))
        figures = totals(read_year(self.user, 2026))
        self.assertEqual((figures["films"], figures["hours"], figures["days"]), (2, 4, 0))

    def test_a_film_waiting_on_the_watchlist_is_caught_up_with(self):
        Watchlist.objects.create(user=self.user, movie=self.new)
        Watchlist.objects.filter(movie=self.new).update(added_date=at(2019, 6))
        self.watch(self.new, at(2026, 2))
        self.watch(self.old, at(2026, 3))
        films, since = caught_up(self.user, read_year(self.user, 2026))
        self.assertEqual(films, [self.new])
        self.assertEqual(since.year, 2019)

    def test_a_film_taken_off_the_watchlist_before_it_was_seen_was_not_waited_for(self):
        Watchlist.objects.create(user=self.user, movie=self.new)
        Watchlist.objects.filter(movie=self.new).update(added_date=at(2015), removed_at=at(2016))
        self.watch(self.new, at(2026, 2))
        self.assertEqual(caught_up(self.user, read_year(self.user, 2026)), ([], None))

    def test_genres_beyond_the_first_ones_are_folded_together(self):
        self.watch(self.old, at(2026, 1, 2))
        self.watch(self.new, at(2026, 1, 3))
        self.watch(self.hidden, at(2026, 1, 4))
        folded = genres(read_year(self.user, 2026), keep=2)
        self.assertEqual(len(folded), 3)
        self.assertEqual(folded[-1], ("", 1))


class SnapshotTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user(username="kept", password="pwd")
        cls.film = Movie.objects.create(title="Kept film", runtime="95", tmdb_vote_average=7.0)
        cls.gone = Movie.objects.create(title="Leaves the catalogue")
        show = TvShow.objects.create(title="Kept show", episode_runtime=40)
        season = TvSeason.objects.create(show=show, season_number=1)
        episode = TvEpisode.objects.create(season=season, episode_number=1)
        Watched.objects.create(user=cls.user, movie=cls.film, watched_date=at(2025, 4), rating=4)
        Watched.objects.create(user=cls.user, movie=cls.gone, watched_date=at(2025, 5))
        TvWatch.objects.create(user=cls.user, episode=episode, watched_date=at(2025, 6))

    def test_a_snapshot_read_back_draws_the_same_year(self):
        facts = gather(self.user, 2025)
        kept = revive(json.loads(json.dumps(snapshot(facts))))
        self.assertEqual(totals(kept.read), totals(facts.read))
        self.assertEqual(kept.grades[0]["mine"], 4)
        self.assertEqual(kept.others, facts.others)

    def test_a_title_gone_from_the_catalogue_drops_out_of_the_snapshot(self):
        data = json.loads(json.dumps(snapshot(gather(self.user, 2025))))
        self.gone.delete()
        self.assertEqual([movie for movie, _ in revive(data).read.films], [self.film])


class SeriesYearTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user(username="cleo", password="pwd")
        cls.show = TvShow.objects.create(title="Long show", episode_runtime=30, genres=["Drama"])
        season = TvSeason.objects.create(show=cls.show, season_number=1)
        cls.episodes = [
            TvEpisode.objects.create(season=season, episode_number=n) for n in range(1, 6)
        ]
        cls.season_row = TvWatch.objects.create(
            user=cls.user, season=season, watched_date=at(2026, 3, 14)
        )

    def tick(self, episode, when, **extra):
        return TvWatch.objects.create(user=self.user, episode=episode, watched_date=when, **extra)

    def test_a_season_marked_at_once_counts_its_episodes_once(self):
        for episode in self.episodes:
            self.tick(episode, at(2026, 3, 14), swept_by=self.season_row)
        read = read_year(self.user, 2026)
        figures = totals(read)
        self.assertEqual((figures["episodes"], figures["series"]), (5, 1))
        # Marked in one go, not watched in one evening; a shared recap knows it too.
        for kept in (read, revive(snapshot(Facts(read=read))).read):
            self.assertIsNone(series(kept, set())[1])

    def test_a_series_knows_its_months_its_end_and_its_longest_evening(self):
        for episode in self.episodes[:3]:
            self.tick(episode, at(2026, 3, 14))
        self.tick(self.episodes[3], at(2026, 4, 2))
        self.tick(self.episodes[4], at(2026, 6, 1))
        TvProgress.objects.update_or_create(
            user=self.user, show=self.show, defaults={"state": TvProgress.WATCHED}
        )
        read = read_year(self.user, 2026)
        (row,), longest = series(read, finished_shows(self.user, {self.show.pk}))
        self.assertEqual(row.months, {3, 4, 6})
        self.assertTrue(row.finished)
        self.assertEqual(longest, (self.show, datetime.date(2026, 3, 14), 3))

    def test_one_episode_a_day_makes_no_longest_evening(self):
        for day, episode in enumerate(self.episodes, start=1):
            self.tick(episode, at(2026, 3, day))
        self.assertIsNone(series(read_year(self.user, 2026), set())[1])

    def test_a_series_graded_stands_beside_the_films_and_is_compared_too(self):
        for episode in self.episodes:
            self.tick(episode, at(2026, 5, 1))
        TvWatch.objects.create(
            user=self.user, show=self.show, rating=4.5, watched_date=at(2026, 5, 1)
        )
        film = Movie.objects.create(title="A film", tmdb_vote_average=6.0)
        Watched.objects.create(user=self.user, movie=film, watched_date=at(2026, 5, 2), rating=3)
        rows = graded(self.user, read_year(self.user, 2026))
        self.assertEqual(
            [row["title"] for row in best_rated(rows, times={}, others={})], [self.show, film]
        )
        compared = {row["title"]: row for row in compare(self.user, rows)["rows"]}
        self.assertEqual(compared[film]["others"], 3.0)
        self.assertNotIn(self.show, compared)

    def test_equal_grades_go_to_the_most_seen_then_others_then_the_latest_seen(self):
        self.show.tmdb_vote_average = 1.0
        self.show.save(update_fields=["tmdb_vote_average"])
        for day in (1, 9):
            self.tick(self.episodes[0], at(2026, 2, day))
        TvWatch.objects.create(
            user=self.user, show=self.show, rating=5, watched_date=at(2026, 2, 9)
        )
        films = {}
        for title, tmdb, days in [
            ("Alpha", 6.0, [3]),
            ("Beta", 7.0, [1, 20]),
            ("Charlie", 9.0, [2]),
            ("Delta", 6.0, [4]),
            ("Echo", 9.5, [5]),
        ]:
            films[title] = Movie.objects.create(title=title, tmdb_vote_average=tmdb)
            for day in days:
                Watched.objects.create(
                    user=self.user,
                    movie=films[title],
                    watched_date=at(2026, 3, day),
                    rating=4 if title == "Echo" else 5,
                )
        kept = snapshot(gather(self.user, 2026, before=False))
        best = [row["title"] for row in draw(revive(kept))["best"]]
        self.assertEqual(
            best, [films["Beta"], self.show, films["Charlie"], films["Delta"], films["Alpha"]]
        )
        del kept["times"]
        best = [row["title"].pk for row in draw(revive(kept))["best"]]
        self.assertEqual(best[:2], [films["Charlie"].pk, films["Beta"].pk])

    def test_a_special_weighs_on_neither_side_of_a_series_grade(self):
        specials = TvSeason.objects.create(show=self.show, season_number=0)
        special = TvEpisode.objects.create(season=specials, episode_number=1)
        self.tick(special, at(2026, 5, 1), rating=5)
        self.tick(self.episodes[0], at(2026, 5, 1), rating=1)
        (row,) = graded(self.user, read_year(self.user, 2026))
        self.assertEqual(row["mine"], 1)

    def test_a_series_creator_and_cast_count_once_for_the_series(self):
        creator = Person.objects.create(name="Showrunner")
        lead = Person.objects.create(name="Lead")
        Credit.objects.create(person=creator, show=self.show, role=Credit.Role.CREATOR)
        Credit.objects.create(person=lead, show=self.show, role=Credit.Role.CAST, order=0)
        for episode in self.episodes:
            self.tick(episode, at(2026, 5, 1))
        made, led = most_seen_people(read_year(self.user, 2026))
        self.assertEqual((made, led), ([(creator, 1)], [(lead, 1)]))

    def test_a_day_names_what_was_seen_and_how_many_episodes(self):
        for episode in self.episodes[:3]:
            self.tick(episode, at(2026, 5, 1))
        days = titles_by_day(read_year(self.user, 2026))
        self.assertEqual(days[datetime.date(2026, 5, 1)], [("Long show", 3)])

    def test_a_series_counts_once_among_the_genres(self):
        for episode in self.episodes:
            self.tick(episode, at(2026, 5, 1))
        self.assertEqual(genres(read_year(self.user, 2026))[0][1], 1)


class AgainstOthersTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        make = get_user_model().objects.create_user
        cls.user = make(username="dana", password="pwd")
        cls.others = [make(username=f"u{n}", password="pwd") for n in range(5)]
        cls.loved = Movie.objects.create(title="Loved", tmdb_vote_average=5.0)
        cls.unknown = Movie.objects.create(title="Nobody graded it")

    def compared(self):
        return compare(self.user, graded(self.user, read_year(self.user, 2026)))

    def grade(self, user, movie, rating, **extra):
        Watched.objects.create(
            user=user, movie=movie, watched_date=at(2026, 2), rating=rating, **extra
        )

    def test_others_are_the_members_who_graded_it_and_not_the_member_themself(self):
        self.grade(self.user, self.loved, 5)
        for other in self.others:
            self.grade(other, self.loved, 2)
        result = self.compared()
        self.assertEqual(result["kinder"][0]["others"], 2)
        self.assertEqual(result["harsher"], [])

    def test_tmdb_fills_in_for_the_grades_a_film_does_not_have_yet(self):
        self.grade(self.user, self.loved, 1)
        Watched.objects.create(
            user=self.others[0], movie=self.loved, watched_date=at(2026, 2), rating=5
        )
        (row,) = self.compared()["rows"]
        self.assertAlmostEqual(row["others"], (5 + 2.5 * 4) / 5)

    def test_a_grade_by_somebody_the_member_blocked_is_not_counted(self):
        me, blocked = a_member("eve"), a_member("mallory")
        Watched.objects.create(user=me, movie=self.unknown, watched_date=at(2026, 2), rating=4)
        self.grade(blocked, self.unknown, 1)
        block(me.fediactor, blocked.fediactor.actor_id)
        rows = compare(me, graded(me, read_year(me, 2026)))["rows"]
        self.assertEqual(rows, [])

    def test_a_grade_kept_private_by_somebody_else_is_not_counted(self):
        Watched.objects.create(
            user=self.user, movie=self.unknown, watched_date=at(2026, 2), rating=4
        )
        self.grade(self.others[0], self.unknown, 1, visibility=Visibility.DIRECT)
        self.assertEqual(self.compared()["rows"], [])


class ChartGeometryTests(SimpleTestCase):
    def test_a_day_is_shaded_by_how_much_was_seen(self):
        self.assertEqual([year_charts.shade(n) for n in (0, 1, 3, 4, 8, 20)], [0, 1, 2, 3, 4, 4])

    def test_the_calendar_holds_every_day_and_greys_out_those_still_to_come(self):
        weeks = year_charts.calendar_weeks(2026, {}, until=datetime.date(2026, 11, 11))
        self.assertEqual(len(weeks["cells"]), 365)
        self.assertEqual(weeks["cells"][-1]["level"], "future")
        self.assertEqual(len(year_charts.calendar_months(2024, {})["cells"]), 366)

    def test_months_in_a_row_make_one_bar(self):
        self.assertEqual(
            year_charts.spans({3, 4, 5, 10}),
            [{"x": 16.67, "width": 25.0}, {"x": 75.0, "width": 8.33}],
        )

    def test_a_ribbon_fills_the_width_and_columns_scale_to_the_tallest(self):
        laid = year_charts.ribbon([("A", 3), ("B", 1)])
        self.assertEqual((laid[0]["width"], laid[1]["x"]), (75.0, 75.0))
        tall, short = year_charts.columns([(1990, 4), (2000, 1)])
        self.assertTrue(tall["top"])
        self.assertEqual((tall["height"], short["height"]), (100, 25))
        self.assertTrue(tall["labelled"] and short["labelled"])

    def test_many_columns_label_one_in_so_many_from_the_tallest(self):
        laid = year_charts.columns([(1880 + 10 * n, 1) for n in range(14)] + [(2020, 9)])
        labelled = [column["label"] for column in laid if column["labelled"]]
        self.assertEqual(labelled, [1900, 1930, 1960, 1990, 2020])

    def test_the_wall_draws_a_few_films_large_and_a_long_year_small(self):
        self.assertEqual(
            [wall_size(n) for n in (5, 30, 90, 300)],
            ["is-large", "is-medium", "is-small", "is-tiny"],
        )

    def test_the_year_being_read_is_always_among_those_offered(self):
        years = list(range(2026, 2017, -1))
        self.assertEqual(offered_years(years, 2026), [2021, 2022, 2023, 2024, 2025, 2026])
        self.assertEqual(offered_years(years, 2019), [2019, 2022, 2023, 2024, 2025, 2026])

    def test_runs_of_days_and_the_favourite_weekday(self):
        days = [datetime.date(2026, 8, d) for d in (1, 2, 3, 8, 15)]
        self.assertEqual(longest_run(days), (3, datetime.date(2026, 8, 1)))
        self.assertEqual(favourite_weekday(days), 5)


class TitlesOfTheYearTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user(username="dora", password="pwd")

        def film(title, **fields):
            return Movie.objects.create(title=title, **fields)

        cls.long = film(
            "Long",
            runtime="200",
            release_date=datetime.date(1960, 1, 1),
            tmdb_vote_count=50,
            production_countries=[{"code": "JP", "name": "Japan"}],
            original_language="ja",
        )
        cls.short = film(
            "Short",
            runtime="80",
            release_date=datetime.date(2020, 1, 1),
            tmdb_vote_count=9000,
            production_countries=[
                {"code": "FR", "name": "France"},
                {"code": "JP", "name": "Japan"},
            ],
            original_language="fr",
        )
        cls.silent = film(
            "Silent",
            production_countries=[{"code": "US", "name": "United States of America"}],
            original_language="xx",
        )
        for movie, grade in ((cls.long, 4.5), (cls.short, 3.0), (cls.silent, 4.5)):
            Watched.objects.create(
                user=cls.user, movie=movie, watched_date=at(2025, 3), rating=grade
            )
        show = TvShow.objects.create(title="Show", original_language="ja")
        season = TvSeason.objects.create(show=show, season_number=1)
        episode = TvEpisode.objects.create(season=season, episode_number=1)
        TvWatch.objects.create(user=cls.user, episode=episode, watched_date=at(2025, 4), rating=3.8)
        cls.read = read_year(cls.user, 2025)

    def test_each_end_is_named_by_the_two_films_that_say_something_of_it(self):
        ends = {end["which"]: end["title"] for end in extremes(self.read)}
        self.assertEqual(ends["longest"], self.long)
        self.assertEqual(ends["shortest"], self.short)
        self.assertEqual(ends["oldest"], self.long)
        self.assertEqual(ends["best_known"], self.short)

    def test_one_film_measured_is_no_end_at_all(self):
        self.read.films = self.read.films[:1]
        self.assertEqual(extremes(self.read), [])

    def test_grades_run_step_by_step_a_series_mean_on_the_nearer_one(self):
        rows = grade_rows(graded(self.user, self.read))
        self.assertEqual([row["step"] for row in rows], [4.5, 4.0, 3.5, 3.0])
        counts = {row["step"]: row["count"] for row in rows}
        self.assertEqual(counts, {4.5: 2, 4.0: 1, 3.5: 0, 3.0: 1})
        self.assertTrue(rows[0]["top"])
        self.assertEqual(rows[0]["stars"], "★★★★½")

    def test_a_coproduction_counts_in_each_country_and_the_us_share_needs_the_us(self):
        drawn = countries(self.read)
        self.assertEqual([(row["code"], row["count"]) for row in drawn["rows"]][0], ("JP", 2))
        self.assertEqual(drawn["count"], 3)
        self.assertEqual(drawn["outside_us"], 67)
        self.assertIsNone(drawn["first_share"])
        lit = {each["name"]: each["count"] for each in drawn["map"]["lit"]}
        self.assertEqual(lit["Japan"], 2)

        self.read.films = [pair for pair in self.read.films if pair[0] != self.silent]
        without_us = countries(self.read)
        self.assertIsNone(without_us["outside_us"])
        self.assertEqual(without_us["first_share"], 100)

    def test_a_title_in_no_language_is_left_out_of_the_languages(self):
        drawn = languages(self.read)
        self.assertEqual(drawn["count"], 2)
        self.assertEqual(drawn["rows"][0]["count"], 2)

    def test_a_country_gone_or_tiny_still_lights_its_dot(self):
        for code, name in (
            ("SU", "USSR, Union of Soviet Socialist Republics"),
            ("HK", "Hong Kong"),
        ):
            Movie.objects.filter(pk=self.long.pk).update(
                production_countries=[{"code": code, "name": code}]
            )
            drawn = countries(read_year(self.user, 2025))
            with self.subTest(code=code):
                self.assertIn(name, {each["name"] for each in drawn["map"]["lit"]})

    def test_a_film_nobody_voted_on_is_the_least_known(self):
        Movie.objects.filter(pk=self.long.pk).update(tmdb_vote_count=0)
        ends = {end["which"]: end["title"] for end in extremes(read_year(self.user, 2025))}
        self.assertEqual(ends["least_known"], self.long)
