"""Narrowing a shelf to a decade, to a genre, or to both at once."""

from datetime import date

from django.contrib.auth import get_user_model
from django.test import RequestFactory, TestCase
from django.urls import reverse
from django.utils import timezone

from moviebuff.shelves import WATCHED, read_shelf, watched_cards
from movies.models import Movie, Watched
from tv.models import TvProgress, TvShow


def _titles(cards):
    return [card["title"] for card in cards]


class NarrowingTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user(username="alice", password="pwd")
        cls.seven = cls.watched("Se7en", date(1995, 9, 22), ["Crime", "Thriller"])
        cls.zodiac = cls.watched("Zodiac", date(2007, 3, 2), ["Crime", "Drama"])
        cls.amelie = cls.watched("Amélie", date(2001, 4, 25), ["Comedy", "Romance"])

    @classmethod
    def watched(cls, title, released, genres):
        movie = Movie.objects.create(
            title=title, tmdb_poster_path="/p.jpg", release_date=released, genres=genres
        )
        Watched.objects.create(user=cls.user, movie=movie, watched_date=timezone.now())
        return movie

    def read(self, query=""):
        request = RequestFactory().get(f"/?{query}")
        request.user = self.user
        return read_shelf(request, WATCHED, watched_cards(self.user))

    def test_a_shelf_offers_the_decades_it_holds_newest_first(self):
        _cards, how = self.read()

        self.assertEqual(how["decades"], [2000, 1990])

    def test_a_shelf_offers_the_genres_it_holds_in_alphabetical_order(self):
        _cards, how = self.read()

        self.assertEqual(how["genres"], ["Comedy", "Crime", "Drama", "Romance", "Thriller"])

    def test_a_decade_leaves_what_came_out_in_those_ten_years(self):
        cards, _how = self.read("decade=2000")

        self.assertEqual(sorted(_titles(cards)), ["Amélie", "Zodiac"])

    def test_a_genre_leaves_what_was_filed_under_it(self):
        cards, _how = self.read("genre=Crime")

        self.assertEqual(sorted(_titles(cards)), ["Se7en", "Zodiac"])

    def test_a_decade_and_a_genre_are_asked_for_together(self):
        cards, _how = self.read("decade=2000&genre=Crime&sort=title")

        self.assertEqual(_titles(cards), ["Zodiac"])

    def test_narrowing_leaves_the_ordering_alone(self):
        cards, _how = self.read("genre=Crime&sort=title&order=desc")

        self.assertEqual(_titles(cards), ["Zodiac", "Se7en"])

    def test_a_shelf_still_counts_everything_it_holds_when_narrowed(self):
        _cards, how = self.read("genre=Crime")

        self.assertEqual(how["holds"], 3)
        self.assertTrue(how["narrowed"])

    def test_a_decade_the_shelf_does_not_hold_is_answered_with_the_shelf(self):
        cards, how = self.read("decade=1970")

        self.assertEqual(len(cards), 3)
        self.assertIsNone(how["decade"])
        self.assertFalse(how["narrowed"])

    def test_a_genre_the_shelf_does_not_hold_is_answered_with_the_shelf(self):
        cards, how = self.read("genre=Western")

        self.assertEqual(len(cards), 3)
        self.assertEqual(how["genre"], "")

    def test_a_decade_that_is_not_a_number_is_answered_with_the_shelf(self):
        cards, how = self.read("decade=nineties")

        self.assertEqual(len(cards), 3)
        self.assertIsNone(how["decade"])

    def test_a_film_nobody_dated_belongs_to_no_decade(self):
        Watched.objects.create(
            user=self.user,
            movie=Movie.objects.create(title="Undated", tmdb_poster_path="/u.jpg"),
            watched_date=timezone.now(),
        )

        cards, how = self.read("decade=2000")

        self.assertEqual(how["decades"], [2000, 1990])
        self.assertNotIn("Undated", _titles(cards))

    def test_the_button_names_only_what_the_reading_changed(self):
        for query, summary in (
            ("", []),
            ("decade=1990", ["1990s"]),
            ("genre=Crime", ["Crime"]),
            ("decade=1990&genre=Crime", ["1990s", "Crime"]),
            ("sort=title", ["Name"]),
            ("sort=title&order=desc", ["Name ↓"]),
            ("order=asc", ["Recently watched ↑"]),
            ("sort=recent&order=desc", []),
            ("decade=1960&genre=Western", []),
        ):
            with self.subTest(query=query):
                _cards, how = self.read(query)

                self.assertEqual([str(part) for part in how["summary"]], summary)

    def test_a_series_is_narrowed_by_the_same_two_things_a_film_is(self):
        show = TvShow.objects.create(
            tmdb_id=1,
            title="Severance",
            tmdb_poster_path="/s.jpg",
            first_air_date=date(2022, 2, 18),
            genres=["Mystery"],
        )
        # The watched shelf reads the fact axis: a series counts through TvProgress alone.
        TvProgress.objects.create(user=self.user, show=show, state=TvProgress.WATCHED)

        cards, how = self.read("decade=2020&genre=Mystery")

        self.assertEqual(_titles(cards), ["Severance"])
        self.assertIn(2020, how["decades"])


class NarrowedPageTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user(username="alice", password="pwd")
        cls.movie = Movie.objects.create(
            title="Se7en",
            tmdb_poster_path="/p.jpg",
            release_date=date(1995, 9, 22),
            genres=["Crime"],
        )
        Watched.objects.create(user=cls.user, movie=cls.movie, watched_date=timezone.now())

    def page(self, query=""):
        return self.client.get(
            reverse("actor", args=["alice"]) + f"?tab=watched&{query}"
        ).content.decode()

    def test_the_controls_offer_the_decades_and_genres_the_shelf_holds(self):
        body = self.page()

        self.assertIn('name="decade"', body)
        self.assertIn('value="1990"', body)
        self.assertIn('name="genre"', body)
        self.assertIn('value="Crime"', body)

    def test_the_folded_controls_say_what_the_shelf_was_narrowed_to(self):
        self.assertIn('<span class="shelf-settings-summary">Sort & filter</span>', self.page())
        self.assertIn(
            '<span class="shelf-settings-summary">1990s · Crime</span>',
            self.page("decade=1990&genre=Crime"),
        )

    def test_a_shelf_narrowed_to_nothing_says_so_and_offers_the_way_back(self):
        second = Movie.objects.create(
            title="Amélie",
            tmdb_poster_path="/a.jpg",
            release_date=date(2001, 4, 25),
            genres=["Comedy"],
        )
        Watched.objects.create(user=self.user, movie=second, watched_date=timezone.now())

        body = self.page("decade=1990&genre=Comedy")

        self.assertIn("Nothing on this shelf matches.", body)
        self.assertIn("?tab=watched", body)

    def test_what_continues_a_narrowed_shelf_stays_narrowed(self):
        for number in range(20):
            movie = Movie.objects.create(
                title=f"Film {number}",
                tmdb_poster_path="/f.jpg",
                release_date=date(1995, 1, 1),
                genres=["Crime"],
            )
            Watched.objects.create(user=self.user, movie=movie, watched_date=timezone.now())

        body = self.page("genre=Crime")

        self.assertIn("genre=Crime", body)


class KindTests(TestCase):
    """Films or series: offered to a shelf that holds both, and only to one."""

    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user(username="alice", password="pwd")
        movie = Movie.objects.create(
            title="Zodiac",
            tmdb_poster_path="/z.jpg",
            release_date=date(2007, 3, 2),
            genres=["Crime"],
        )
        Watched.objects.create(user=cls.user, movie=movie, watched_date=timezone.now())

    def add_a_series(self):
        show = TvShow.objects.create(
            tmdb_id=1,
            title="Severance",
            tmdb_poster_path="/s.jpg",
            first_air_date=date(2022, 2, 18),
            genres=["Mystery"],
        )
        TvProgress.objects.create(user=self.user, show=show, state=TvProgress.WATCHED)

    def read(self, query=""):
        request = RequestFactory().get(f"/?{query}")
        request.user = self.user
        return read_shelf(request, WATCHED, watched_cards(self.user))

    def page(self, query=""):
        return self.client.get(
            reverse("actor", args=["alice"]) + f"?tab=watched&{query}"
        ).content.decode()

    def test_a_kind_leaves_only_that_kind(self):
        self.add_a_series()

        for kind, title in (("movie", "Zodiac"), ("tv", "Severance")):
            with self.subTest(kind=kind):
                cards, how = self.read(f"kind={kind}")

                self.assertEqual(_titles(cards), [title])
                self.assertEqual(how["kind"], kind)
                self.assertTrue(how["narrowed"])

    def test_the_decades_and_genres_offered_are_those_of_the_kind_kept(self):
        self.add_a_series()

        _cards, how = self.read("kind=movie")

        self.assertEqual(how["decades"], [2000])
        self.assertEqual(how["genres"], ["Crime"])

    def test_a_shelf_still_counts_both_kinds_when_kept_to_one(self):
        self.add_a_series()

        _cards, how = self.read("kind=tv")

        self.assertEqual(how["holds"], 2)

    def test_a_kind_nobody_minted_is_answered_with_the_shelf(self):
        self.add_a_series()

        cards, how = self.read("kind=podcast")

        self.assertEqual(len(cards), 2)
        self.assertEqual(how["kind"], "")
        self.assertFalse(how["narrowed"])

    def test_the_kind_kept_is_named_first(self):
        self.add_a_series()

        _cards, how = self.read("kind=tv&sort=title")

        self.assertEqual([str(part) for part in how["summary"]], ["Series", "Name"])

    def test_a_shelf_of_one_kind_is_not_kept_to_the_other(self):
        cards, how = self.read("kind=tv")

        self.assertEqual(_titles(cards), ["Zodiac"])
        self.assertFalse(how["mixed"])
        self.assertFalse(how["narrowed"])

    def test_the_controls_offer_the_kinds_only_to_a_shelf_holding_both(self):
        self.assertNotIn('name="kind"', self.page())

        self.add_a_series()
        body = self.page("kind=tv")

        self.assertIn('name="kind"', body)
        self.assertRegex(body, r'value="tv" id="shelf-kind-tv"\s+autocomplete="off" checked')
