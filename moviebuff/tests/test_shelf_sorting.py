"""Reading a shelf by something other than the order it is kept in."""

from datetime import date, timedelta

from django.contrib.auth import get_user_model
from django.test import RequestFactory, TestCase
from django.urls import reverse
from django.utils import timezone

from moviebuff.shelves import (
    RATING,
    WATCHED,
    WATCHLIST,
    arrange,
    arrangement,
    watched_cards,
)
from movies.models import Movie, Watched
from tv.models import TvEpisode, TvSeason, TvShelf, TvShow, TvWatch


def _titles(cards):
    return [card["title"] for card in cards]


class ArrangementTests(TestCase):
    """What the address asks for, and what it falls back to when it asks badly."""

    def setUp(self):
        self.requests = RequestFactory()

    def read(self, query, shelf=WATCHED):
        return arrangement(self.requests.get(f"/?{query}"), shelf)

    def test_a_shelf_opens_on_its_own_order_newest_first(self):
        how = self.read("")

        self.assertEqual(how["sort"], "recent")
        self.assertTrue(how["descending"])

    def test_a_name_opens_at_the_first_letter_rather_than_the_last(self):
        self.assertFalse(self.read("sort=title")["descending"])

    def test_a_direction_asked_for_is_the_direction_read(self):
        self.assertFalse(self.read("sort=released&order=asc")["descending"])
        self.assertTrue(self.read("sort=title&order=desc")["descending"])

    def test_an_ordering_nobody_minted_falls_back_to_the_shelf_s_own(self):
        self.assertEqual(self.read("sort=popularity")["sort"], "recent")

    def test_a_direction_spelled_some_other_way_falls_back(self):
        self.assertTrue(self.read("sort=released&order=downwards")["descending"])

    def test_a_watchlist_is_not_offered_a_grade_nobody_gave_it(self):
        offered = [option["key"] for option in self.read("", WATCHLIST)["options"]]

        self.assertNotIn(RATING, offered)
        self.assertEqual(self.read("sort=rating", WATCHLIST)["sort"], "recent")


class ArrangeTests(TestCase):
    """Cards read in an order, and what happens to what cannot be read."""

    def cards(self, *values):
        return [
            {"title": title, "when": when, "released": released, "rating": None, "minutes": None}
            for title, when, released in values
        ]

    def test_a_name_is_read_regardless_of_case(self):
        cards = self.cards(
            ("Zodiac", 1, None), ("amélie", 2, None), ("Brazil", 3, None)
        )

        read = arrange(cards, {"sort": "title", "descending": False})

        self.assertEqual(_titles(read), ["amélie", "Brazil", "Zodiac"])

    def test_what_the_shelf_cannot_order_sits_at_the_end_either_way_round(self):
        cards = self.cards(
            ("Known", 1, date(1999, 1, 1)),
            ("Unknown", 2, None),
            ("Older", 3, date(1975, 1, 1)),
        )

        newest = arrange(cards, {"sort": "released", "descending": True})
        oldest = arrange(cards, {"sort": "released", "descending": False})

        self.assertEqual(_titles(newest), ["Known", "Older", "Unknown"])
        self.assertEqual(_titles(oldest), ["Older", "Known", "Unknown"])

    def test_things_that_tie_are_read_by_name_whichever_way_round(self):
        cards = self.cards(
            ("Zodiac", 1, date(1999, 1, 1)),
            ("Amélie", 2, date(1999, 1, 1)),
        )

        for descending in (True, False):
            with self.subTest(descending=descending):
                read = arrange(cards, {"sort": "released", "descending": descending})
                self.assertEqual(_titles(read), ["Amélie", "Zodiac"])


class ShelfValuesTests(TestCase):
    """What a card carries for the shelf to be read by."""

    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user(username="alice", password="pwd")

    def test_a_film_carries_its_length_its_release_and_the_grade_it_was_given(self):
        movie = Movie.objects.create(
            title="Heat", tmdb_poster_path="/h.jpg", runtime="170",
            release_date=date(1995, 12, 15),
        )
        Watched.objects.create(
            user=self.user, movie=movie, watched_date=timezone.now(), rating=4.5
        )

        card = watched_cards(self.user)[0]

        self.assertEqual(card["minutes"], 170)
        self.assertEqual(card["released"], date(1995, 12, 15))
        self.assertEqual(card["rating"], 4.5)

    def test_a_length_tmdb_does_not_know_is_not_a_film_that_lasts_no_time(self):
        movie = Movie.objects.create(title="Short", tmdb_poster_path="/s.jpg", runtime="0")
        Watched.objects.create(user=self.user, movie=movie, watched_date=timezone.now())

        self.assertIsNone(watched_cards(self.user)[0]["minutes"])

    def test_a_series_runs_as_long_as_all_of_its_episodes_together(self):
        show = TvShow.objects.create(
            tmdb_id=1, title="Severance", tmdb_poster_path="/s.jpg", episode_runtime=45
        )
        TvSeason.objects.create(show=show, season_number=1, episode_count=9)
        TvSeason.objects.create(show=show, season_number=2, episode_count=10)
        TvShelf.objects.create(user=self.user, show=show, state=TvShelf.WATCHED)

        self.assertEqual(watched_cards(self.user)[0]["minutes"], 19 * 45)

    def test_a_season_holds_at_least_the_episodes_catalogued_under_it(self):
        show = TvShow.objects.create(
            tmdb_id=2, title="Opened", tmdb_poster_path="/o.jpg", episode_runtime=30
        )
        # TMDB has not said how many the season holds; the rows have.
        season = TvSeason.objects.create(show=show, season_number=1, episode_count=0)
        TvEpisode.objects.create(season=season, episode_number=1)
        TvEpisode.objects.create(season=season, episode_number=2)
        TvShelf.objects.create(user=self.user, show=show, state=TvShelf.WATCHED)

        self.assertEqual(watched_cards(self.user)[0]["minutes"], 60)

    def test_a_series_is_graded_by_what_the_member_gave_its_parts(self):
        show = TvShow.objects.create(tmdb_id=3, title="Graded", tmdb_poster_path="/g.jpg")
        season = TvSeason.objects.create(show=show, season_number=1)
        first = TvEpisode.objects.create(season=season, episode_number=1)
        second = TvEpisode.objects.create(season=season, episode_number=2)
        TvShelf.objects.create(user=self.user, show=show, state=TvShelf.WATCHED)
        now = timezone.now()
        TvWatch.objects.create(user=self.user, episode=first, watched_date=now, rating=5.0)
        TvWatch.objects.create(user=self.user, episode=second, watched_date=now, rating=3.0)

        self.assertEqual(watched_cards(self.user)[0]["rating"], 4.0)

    def test_a_series_is_graded_by_the_most_recent_grade_of_each_part(self):
        show = TvShow.objects.create(tmdb_id=4, title="Regraded", tmdb_poster_path="/r.jpg")
        TvShelf.objects.create(user=self.user, show=show, state=TvShelf.WATCHED)
        now = timezone.now()
        TvWatch.objects.create(
            user=self.user, show=show, watched_date=now - timedelta(days=2), rating=1.0
        )
        TvWatch.objects.create(user=self.user, show=show, watched_date=now, rating=5.0)

        self.assertEqual(watched_cards(self.user)[0]["rating"], 5.0)

    def test_a_grade_somebody_else_gave_is_not_this_member_s(self):
        bob = get_user_model().objects.create_user(username="bob", password="pwd")
        show = TvShow.objects.create(tmdb_id=5, title="Shared", tmdb_poster_path="/s.jpg")
        TvShelf.objects.create(user=self.user, show=show, state=TvShelf.WATCHED)
        TvWatch.objects.create(
            user=bob, show=show, watched_date=timezone.now(), rating=5.0
        )

        self.assertIsNone(watched_cards(self.user)[0]["rating"])


class ShelfPageTests(TestCase):
    """The controls, and what asking for an ordering does to the page."""

    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user(username="alice", password="pwd")
        cls.zodiac = Movie.objects.create(
            title="Zodiac", tmdb_poster_path="/z.jpg", release_date=date(2007, 3, 2)
        )
        cls.amelie = Movie.objects.create(
            title="Amélie", tmdb_poster_path="/a.jpg", release_date=date(2001, 4, 25)
        )
        now = timezone.now()
        Watched.objects.create(user=cls.user, movie=cls.zodiac, watched_date=now)
        Watched.objects.create(
            user=cls.user, movie=cls.amelie, watched_date=now - timedelta(days=10)
        )

    def order_on(self, query=""):
        body = self.client.get(
            reverse("actor", args=["alice"]) + f"?tab=watched&{query}"
        ).content.decode()
        return sorted(
            (body.index(f'data-item-key="movie-{movie.id}"'), movie.title)
            for movie in (self.zodiac, self.amelie)
        )

    def test_the_shelf_opens_on_what_was_watched_most_recently(self):
        self.assertEqual([title for _at, title in self.order_on()], ["Zodiac", "Amélie"])

    def test_asking_for_a_name_reads_the_shelf_by_name(self):
        self.assertEqual(
            [title for _at, title in self.order_on("sort=title")], ["Amélie", "Zodiac"]
        )

    def test_asking_for_the_other_direction_turns_the_shelf_around(self):
        self.assertEqual(
            [title for _at, title in self.order_on("sort=title&order=desc")],
            ["Zodiac", "Amélie"],
        )

    def test_the_controls_stand_above_the_shelf_they_read(self):
        body = self.client.get(
            reverse("actor", args=["alice"]) + "?tab=watched"
        ).content.decode()

        self.assertIn('class="shelf-controls"', body)
        self.assertIn('name="sort"', body)

    def test_an_empty_shelf_is_not_given_controls_to_order_nothing_by(self):
        bob = get_user_model().objects.create_user(username="bob", password="pwd")
        self.client.force_login(bob)

        body = self.client.get(
            reverse("actor", args=["bob"]) + "?tab=watched"
        ).content.decode()

        self.assertNotIn('class="shelf-controls"', body)

    def test_what_continues_the_shelf_keeps_the_ordering_it_was_read_in(self):
        for number in range(20):
            movie = Movie.objects.create(title=f"Film {number}", tmdb_poster_path="/f.jpg")
            Watched.objects.create(user=self.user, movie=movie, watched_date=timezone.now())

        body = self.client.get(
            reverse("actor", args=["alice"]) + "?tab=watched&sort=title&order=desc"
        ).content.decode()

        self.assertIn("sort=title", body)
        self.assertIn("order=desc", body)
