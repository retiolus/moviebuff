"""What a shelf holds, and the order it holds it in."""

from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from moviebuff.shelves import watched_cards, watchlist_cards
from movies.models import Movie, Watched, Watchlist
from tv.models import TvEpisode, TvSeason, TvShelf, TvShow, TvWatch


def _keys(cards):
    return [card["key"] for card in cards]


class WatchedOrderTests(TestCase):
    """The shelf is ordered by when a thing was seen, not by when it was entered."""

    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user(username="alice", password="pwd")
        cls.recent = Movie.objects.create(title="Recent", tmdb_poster_path="/r.jpg")
        cls.old = Movie.objects.create(title="Old", tmdb_poster_path="/o.jpg")

    def test_a_film_logged_today_as_seen_years_ago_sits_among_those_years(self):
        now = timezone.now()
        Watched.objects.create(user=self.user, movie=self.recent, watched_date=now)
        Watched.objects.create(
            user=self.user, movie=self.old, watched_date=now - timedelta(days=1000)
        )

        self.assertEqual(
            _keys(watched_cards(self.user)),
            [f"movie-{self.recent.id}", f"movie-{self.old.id}"],
        )

    def test_a_show_with_no_viewing_is_dated_by_the_day_it_was_shelved(self):
        show = TvShow.objects.create(tmdb_id=1, title="Shelved", tmdb_poster_path="/s.jpg")
        TvShelf.objects.create(user=self.user, show=show, state=TvShelf.WATCHED)
        Watched.objects.create(
            user=self.user, movie=self.old, watched_date=timezone.now() - timedelta(days=2)
        )

        self.assertEqual(
            _keys(watched_cards(self.user)), [f"tv-{show.id}", f"movie-{self.old.id}"]
        )

    def test_a_show_marked_watched_long_ago_rises_when_an_episode_is_logged_now(self):
        show = TvShow.objects.create(tmdb_id=2, title="Severance", tmdb_poster_path="/s.jpg")
        season = TvSeason.objects.create(show=show, season_number=1)
        episode = TvEpisode.objects.create(season=season, episode_number=1)
        shelf = TvShelf.objects.create(user=self.user, show=show, state=TvShelf.WATCHED)
        # The shelf was moved long ago, and nothing since has touched it.
        TvShelf.objects.filter(pk=shelf.pk).update(
            updated_at=timezone.now() - timedelta(days=1000)
        )
        Watched.objects.create(
            user=self.user, movie=self.old, watched_date=timezone.now() - timedelta(days=2)
        )
        self.assertEqual(
            _keys(watched_cards(self.user)), [f"movie-{self.old.id}", f"tv-{show.id}"]
        )

        TvWatch.objects.create(user=self.user, episode=episode, watched_date=timezone.now())

        self.assertEqual(
            _keys(watched_cards(self.user)), [f"tv-{show.id}", f"movie-{self.old.id}"]
        )

    def test_a_show_watched_years_ago_sinks_below_what_was_seen_since(self):
        show = TvShow.objects.create(tmdb_id=3, title="Older", tmdb_poster_path="/s.jpg")
        TvShelf.objects.create(user=self.user, show=show, state=TvShelf.WATCHED)
        # Shelved now, but said to have been seen in another decade.
        TvWatch.objects.create(
            user=self.user, show=show, watched_date=timezone.now() - timedelta(days=1000)
        )
        Watched.objects.create(
            user=self.user, movie=self.old, watched_date=timezone.now() - timedelta(days=2)
        )

        self.assertEqual(
            _keys(watched_cards(self.user)), [f"movie-{self.old.id}", f"tv-{show.id}"]
        )

    def test_a_viewing_logged_by_somebody_else_does_not_date_the_shelf(self):
        bob = get_user_model().objects.create_user(username="bob", password="pwd")
        show = TvShow.objects.create(tmdb_id=4, title="Shared", tmdb_poster_path="/s.jpg")
        shelf = TvShelf.objects.create(user=self.user, show=show, state=TvShelf.WATCHED)
        TvShelf.objects.filter(pk=shelf.pk).update(
            updated_at=timezone.now() - timedelta(days=1000)
        )
        TvWatch.objects.create(user=bob, show=show, watched_date=timezone.now())
        Watched.objects.create(
            user=self.user, movie=self.old, watched_date=timezone.now() - timedelta(days=2)
        )

        self.assertEqual(
            _keys(watched_cards(self.user)), [f"movie-{self.old.id}", f"tv-{show.id}"]
        )


class WatchlistOrderTests(TestCase):
    """The watchlist is ordered by when a thing was added to it."""

    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user(username="alice", password="pwd")

    def test_the_most_recently_added_comes_first(self):
        first = Movie.objects.create(title="First", tmdb_poster_path="/f.jpg")
        second = Movie.objects.create(title="Second", tmdb_poster_path="/s.jpg")
        row = Watchlist.objects.create(user=self.user, movie=first)
        Watchlist.objects.filter(pk=row.pk).update(
            added_date=timezone.now() - timedelta(days=30)
        )
        Watchlist.objects.create(user=self.user, movie=second)
        show = TvShow.objects.create(tmdb_id=5, title="Wished", tmdb_poster_path="/w.jpg")
        shelf = TvShelf.objects.create(user=self.user, show=show, state=TvShelf.WATCHLIST)
        TvShelf.objects.filter(pk=shelf.pk).update(
            updated_at=timezone.now() - timedelta(days=15)
        )

        self.assertEqual(
            _keys(watchlist_cards(self.user)),
            [f"movie-{second.id}", f"tv-{show.id}", f"movie-{first.id}"],
        )


class MarkedAtAnyLevelTests(TestCase):
    """A series is marked wherever the member happens to be when they mark it."""

    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user(username="alice", password="pwd")
        cls.show = TvShow.objects.create(
            tmdb_id=100, title="Grand Blue Dreaming", tmdb_poster_path="/g.jpg"
        )
        cls.first = TvSeason.objects.create(show=cls.show, season_number=1)
        cls.second = TvSeason.objects.create(show=cls.show, season_number=2)

    def watched(self):
        return _keys(watched_cards(self.user))

    def test_a_season_marked_watched_puts_its_series_on_the_watched_shelf(self):
        TvShelf.objects.create(user=self.user, season=self.first, state=TvShelf.WATCHED)

        self.assertEqual(self.watched(), [f"tv-{self.show.id}"])

    def test_an_episode_ticked_off_puts_its_series_on_the_watched_shelf(self):
        episode = TvEpisode.objects.create(season=self.second, episode_number=9)
        TvWatch.objects.create(
            user=self.user, episode=episode, watched_date=timezone.now()
        )

        self.assertEqual(self.watched(), [f"tv-{self.show.id}"])

    def test_a_series_marked_at_several_levels_stands_on_the_shelf_once(self):
        TvShelf.objects.create(user=self.user, season=self.first, state=TvShelf.WATCHED)
        TvShelf.objects.create(user=self.user, season=self.second, state=TvShelf.WATCHING)
        episode = TvEpisode.objects.create(season=self.second, episode_number=9)
        TvWatch.objects.create(
            user=self.user, episode=episode, watched_date=timezone.now()
        )

        self.assertEqual(self.watched(), [f"tv-{self.show.id}"])

    def test_what_the_member_said_about_the_series_outranks_what_is_under_it(self):
        TvShelf.objects.create(user=self.user, show=self.show, state=TvShelf.DROPPED)
        TvShelf.objects.create(user=self.user, season=self.first, state=TvShelf.WATCHED)

        self.assertEqual(self.watched(), [])

    def test_a_season_wished_for_puts_its_series_on_the_watchlist(self):
        TvShelf.objects.create(user=self.user, season=self.second, state=TvShelf.WATCHLIST)

        self.assertEqual(_keys(watchlist_cards(self.user)), [f"tv-{self.show.id}"])

    def test_a_series_started_is_no_longer_one_the_member_means_to_watch(self):
        TvShelf.objects.create(user=self.user, show=self.show, state=TvShelf.WATCHLIST)
        episode = TvEpisode.objects.create(season=self.first, episode_number=1)
        TvWatch.objects.create(
            user=self.user, episode=episode, watched_date=timezone.now()
        )

        # The mark on the series as a whole is what they said last about it.
        self.assertEqual(self.watched(), [])
        self.assertEqual(_keys(watchlist_cards(self.user)), [f"tv-{self.show.id}"])
