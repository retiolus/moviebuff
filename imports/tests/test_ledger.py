"""What a log of viewings, one row per play, amounts to once folded into entries."""

import datetime

from django.test import SimpleTestCase

from imports.sources import DROPPED, MOVIE, TV, WATCHED, WATCHLIST
from imports.sources.ledger import CROWDED_DAY, Ledger, Work, crowded

HEAT = Work(key="1", title="Heat", year=1995, ids={"tmdb": "949"})
SEVERANCE = Work(key="7", title="Severance", year=2022, ids={"tmdb": "95396"})
DAY = datetime.date(2022, 2, 18)


def by_ref(entries):
    return {entry.source_ref: entry for entry in entries}


class FilmTests(SimpleTestCase):
    def test_every_viewing_is_kept_in_order_and_the_film_dated_by_its_first(self):
        ledger = Ledger()
        ledger.watch_film(HEAT, "p2", DAY)
        ledger.watch_film(HEAT, "p3", None)
        ledger.watch_film(HEAT, "p1", DAY - datetime.timedelta(days=400))

        (heat,) = ledger.entries()

        self.assertEqual(heat.kind, MOVIE)
        self.assertEqual(heat.shelf, WATCHED)
        self.assertEqual(
            heat.viewings,
            (("p3", None), ("p1", DAY - datetime.timedelta(days=400)), ("p2", DAY)),
        )
        self.assertEqual(heat.watched_date, DAY - datetime.timedelta(days=400))
        self.assertTrue(heat.rewatch)

    def test_a_graded_film_never_logged_is_seen_without_a_viewing(self):
        ledger = Ledger()
        ledger.film(HEAT).rating = 4.5

        (heat,) = ledger.entries()

        self.assertEqual((heat.shelf, heat.rating, heat.viewings), (WATCHED, 4.5, ()))
        self.assertFalse(heat.rewatch)

    def test_a_film_only_wanted_is_on_the_watchlist_and_one_only_named_is_left_out(self):
        ledger = Ledger()
        ledger.film(HEAT).watchlist = True
        ledger.film(Work(key="2", title="Thief"))

        self.assertEqual([entry.shelf for entry in ledger.entries()], [WATCHLIST])

    def test_a_film_only_on_a_list_still_comes_for_the_list(self):
        ledger = Ledger()
        ledger.film(HEAT).places.append(("heists", 1, ""))

        (heat,) = ledger.entries()

        self.assertEqual((heat.shelf, heat.lists), ("", (("heists", 1, ""),)))

    def test_a_title_without_a_key_is_never_filed(self):
        ledger = Ledger()
        ledger.watch_film(Work(key=""), "p1", DAY)
        ledger.watch_episode(None, 1, 1, DAY)

        self.assertEqual(ledger.entries(), [])


class SeriesTests(SimpleTestCase):
    def test_an_episode_keeps_the_day_it_was_first_seen_an_undated_play_counting_last(self):
        ledger = Ledger()
        ledger.watch_episode(SEVERANCE, 1, 2, DAY + datetime.timedelta(days=7))
        ledger.watch_episode(SEVERANCE, 1, 2, DAY)
        ledger.watch_episode(SEVERANCE, 1, 2, None)
        ledger.watch_episode(SEVERANCE, 1, 1, None)

        (season,) = ledger.entries()

        self.assertEqual(season.kind, TV)
        self.assertEqual(season.source_ref, "season:7:1")
        self.assertEqual(season.episode_days, ((1, None), (2, DAY)))
        self.assertEqual((season.episodes_watched, season.episode_numbers), (2, (1, 2)))
        self.assertEqual(season.watched_date, DAY)

    def test_a_graded_episode_counts_as_seen_without_a_day(self):
        ledger = Ledger()
        ledger.grade_episode(SEVERANCE, 1, 3, 4.0)

        (season,) = ledger.entries()

        self.assertEqual(season.episode_days, ((3, None),))
        self.assertEqual(season.episode_ratings, ((3, 4.0),))

    def test_seasons_come_before_their_series_and_a_hidden_one_seen_is_dropped(self):
        ledger = Ledger()
        ledger.show(SEVERANCE).hidden = True
        ledger.watch_episode(SEVERANCE, 1, 1, DAY)

        season, show = ledger.entries()

        self.assertEqual((season.source_ref, show.source_ref), ("season:7:1", "show:7"))
        self.assertEqual(show.shelf, DROPPED)

    def test_a_series_graded_but_never_logged_is_seen_and_one_only_wanted_is_wanted(self):
        graded = Ledger()
        graded.show(SEVERANCE).rating = 5.0
        wanted = Ledger()
        wanted.show(SEVERANCE).watchlist = True

        self.assertEqual(graded.entries()[0].shelf, WATCHED)
        self.assertEqual(wanted.entries()[0].shelf, WATCHLIST)


class TitleTests(SimpleTestCase):
    def test_a_grade_or_a_standing_is_kept_with_the_day_it_was_given(self):
        found = Ledger().show(SEVERANCE)

        found.grade(4.5, DAY)
        found.intend(DAY - datetime.timedelta(days=2))
        found.give_up(DAY + datetime.timedelta(days=3))

        self.assertEqual((found.rating, found.rated_on), (4.5, DAY))
        self.assertTrue(found.watchlist)
        self.assertEqual(found.listed_on, DAY - datetime.timedelta(days=2))
        self.assertTrue(found.hidden)
        self.assertEqual(found.hidden_on, DAY + datetime.timedelta(days=3))

    def test_no_grade_dates_nothing(self):
        found = Ledger().film(HEAT)

        found.grade(None, DAY)

        self.assertIsNone(found.rated_on)

    def test_the_latest_comment_is_kept_whatever_order_they_come_in(self):
        for order in ((0, 1), (1, 0)):
            found = Ledger().film(HEAT)
            comments = [
                ("First.", "2022-02-18T20:00:00.000Z", False, "en"),
                ("Second.", "2022-03-01T20:00:00.000Z", True, "fr"),
            ]
            for place in order:
                text, written, spoiler, language = comments[place]
                found.comment(text, written, spoiler=spoiler, language=language)

            with self.subTest(order=order):
                self.assertEqual(found.review, "Second.")
                self.assertEqual(found.reviewed_on, datetime.date(2022, 3, 1))
                self.assertTrue(found.spoiler)
                self.assertEqual(found.language, "fr")


class CrowdedDayTests(SimpleTestCase):
    def test_only_a_day_past_the_most_anybody_watches_is_crowded(self):
        busy = DAY + datetime.timedelta(days=1)
        days = [DAY] * CROWDED_DAY + [busy] * (CROWDED_DAY + 1) + [None] * 100

        self.assertEqual(crowded(days), {busy})
