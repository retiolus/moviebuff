"""What a shelf holds, and the order it holds it in."""

from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from moviebuff.shelves import watched_cards, watching_cards, watchlist_cards
from movies.models import Movie, Watched, Watchlist
from tv.models import TvEpisode, TvProgress, TvSeason, TvShow, TvWatch, TvWatchlist
from tv.services.viewings import quick_watch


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

    def test_a_rewatched_film_shows_the_grade_its_first_viewing_holds(self):
        now = timezone.now()
        Watched.objects.create(
            user=self.user, movie=self.old, watched_date=now - timedelta(days=400), rating=8
        )
        Watched.objects.create(user=self.user, movie=self.old, watched_date=now)

        (card,) = watched_cards(self.user)

        self.assertEqual((card["when"], card["rating"]), (now, 8))

    def test_a_show_with_no_viewing_is_dated_by_the_day_it_was_shelved(self):
        show = TvShow.objects.create(tmdb_id=1, title="Shelved", tmdb_poster_path="/s.jpg")
        TvProgress.objects.create(user=self.user, show=show, state=TvProgress.WATCHED)
        Watched.objects.create(
            user=self.user, movie=self.old, watched_date=timezone.now() - timedelta(days=2)
        )

        self.assertEqual(_keys(watched_cards(self.user)), [f"tv-{show.id}", f"movie-{self.old.id}"])

    def test_a_show_marked_watched_long_ago_rises_when_an_episode_is_logged_now(self):
        show = TvShow.objects.create(tmdb_id=2, title="Severance", tmdb_poster_path="/s.jpg")
        season = TvSeason.objects.create(show=show, season_number=1)
        episode = TvEpisode.objects.create(season=season, episode_number=1)
        progress = TvProgress.objects.create(user=self.user, show=show, state=TvProgress.WATCHED)
        TvProgress.objects.filter(pk=progress.pk).update(
            updated_at=timezone.now() - timedelta(days=1000)
        )
        Watched.objects.create(
            user=self.user, movie=self.old, watched_date=timezone.now() - timedelta(days=2)
        )
        self.assertEqual(_keys(watched_cards(self.user)), [f"movie-{self.old.id}", f"tv-{show.id}"])

        TvWatch.objects.create(user=self.user, episode=episode, watched_date=timezone.now())

        self.assertEqual(_keys(watched_cards(self.user)), [f"tv-{show.id}", f"movie-{self.old.id}"])

    def test_a_show_watched_years_ago_sinks_below_what_was_seen_since(self):
        show = TvShow.objects.create(tmdb_id=3, title="Older", tmdb_poster_path="/s.jpg")
        TvProgress.objects.create(user=self.user, show=show, state=TvProgress.WATCHED)
        TvWatch.objects.create(
            user=self.user, show=show, watched_date=timezone.now() - timedelta(days=1000)
        )
        Watched.objects.create(
            user=self.user, movie=self.old, watched_date=timezone.now() - timedelta(days=2)
        )

        self.assertEqual(_keys(watched_cards(self.user)), [f"movie-{self.old.id}", f"tv-{show.id}"])

    def test_a_viewing_logged_by_somebody_else_does_not_date_the_shelf(self):
        bob = get_user_model().objects.create_user(username="bob", password="pwd")
        show = TvShow.objects.create(tmdb_id=4, title="Shared", tmdb_poster_path="/s.jpg")
        progress = TvProgress.objects.create(user=self.user, show=show, state=TvProgress.WATCHED)
        TvProgress.objects.filter(pk=progress.pk).update(
            updated_at=timezone.now() - timedelta(days=1000)
        )
        TvWatch.objects.create(user=bob, show=show, watched_date=timezone.now())
        Watched.objects.create(
            user=self.user, movie=self.old, watched_date=timezone.now() - timedelta(days=2)
        )

        self.assertEqual(_keys(watched_cards(self.user)), [f"movie-{self.old.id}", f"tv-{show.id}"])


class WatchlistOrderTests(TestCase):
    """The watchlist is ordered by when a thing was added to it."""

    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user(username="alice", password="pwd")

    def test_the_most_recently_added_comes_first(self):
        first = Movie.objects.create(title="First", tmdb_poster_path="/f.jpg")
        second = Movie.objects.create(title="Second", tmdb_poster_path="/s.jpg")
        row = Watchlist.objects.create(user=self.user, movie=first)
        Watchlist.objects.filter(pk=row.pk).update(added_date=timezone.now() - timedelta(days=30))
        Watchlist.objects.create(user=self.user, movie=second)
        show = TvShow.objects.create(tmdb_id=5, title="Wished", tmdb_poster_path="/w.jpg")
        # A series' watchlist date is when it was added, as a film's is.
        wished = TvWatchlist.objects.create(user=self.user, show=show)
        TvWatchlist.objects.filter(pk=wished.pk).update(
            added_date=timezone.now() - timedelta(days=15)
        )

        self.assertEqual(
            _keys(watchlist_cards(self.user)),
            [f"movie-{second.id}", f"tv-{show.id}", f"movie-{first.id}"],
        )


class ShelvedAtAnyLevelTests(TestCase):
    """A series is shelved wherever the member happens to be when they shelve it."""

    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user(username="alice", password="pwd")
        cls.show = TvShow.objects.create(
            tmdb_id=100, title="Grand Blue Dreaming", tmdb_poster_path="/g.jpg"
        )
        # Ten episodes each: a season the catalogue says holds one is finished by its first tick.
        cls.first = TvSeason.objects.create(show=cls.show, season_number=1, episode_count=10)
        cls.second = TvSeason.objects.create(show=cls.show, season_number=2, episode_count=10)

    def watched(self):
        return _keys(watched_cards(self.user))

    def watching(self):
        return _keys(watching_cards(self.user))

    def test_a_season_marked_watched_puts_its_series_on_the_watched_shelf(self):
        TvProgress.objects.create(user=self.user, season=self.first, state=TvProgress.WATCHED)

        self.assertEqual(self.watched(), [f"tv-{self.show.id}"])

    def test_an_episode_ticked_off_puts_its_series_on_the_watching_shelf(self):
        # Through the service: standing is counted, and a row written straight into the table is one
        # nothing counted (`rebuild_tv_progress`).
        episode = TvEpisode.objects.create(season=self.second, episode_number=9)
        quick_watch(self.user, episode)

        self.assertEqual(self.watching(), [f"tv-{self.show.id}"])
        self.assertEqual(self.watched(), [])

    def test_a_series_shelved_at_several_levels_stands_on_the_shelf_once(self):
        TvProgress.objects.create(user=self.user, season=self.first, state=TvProgress.WATCHED)
        TvProgress.objects.create(user=self.user, season=self.second, state=TvProgress.WATCHING)

        # Two standings, one series, one card: it appears on each shelf its seasons put it on.
        self.assertEqual(self.watched(), [f"tv-{self.show.id}"])
        self.assertEqual(self.watching(), [f"tv-{self.show.id}"])

    def test_giving_up_on_the_series_outranks_what_is_shelved_under_it(self):
        # Giving up is the one decision no count can notice.
        TvProgress.objects.create(user=self.user, show=self.show, state=TvProgress.DROPPED)
        TvProgress.objects.create(user=self.user, season=self.first, state=TvProgress.WATCHED)

        self.assertEqual(self.watched(), [])

    def test_a_season_wished_for_puts_its_series_on_the_watchlist(self):
        TvWatchlist.objects.create(user=self.user, season=self.second)

        self.assertEqual(_keys(watchlist_cards(self.user)), [f"tv-{self.show.id}"])

    def test_a_series_on_the_list_and_under_way_stands_on_both_shelves(self):
        # Otherwise starting the series would take it off the list.
        profile = self.user.userprofile
        profile.watching_clears_watchlist = False
        profile.save(update_fields=["watching_clears_watchlist"])
        TvWatchlist.objects.create(user=self.user, show=self.show)
        episode = TvEpisode.objects.create(season=self.first, episode_number=1)
        quick_watch(self.user, episode)

        self.assertEqual(self.watching(), [f"tv-{self.show.id}"])
        self.assertEqual(_keys(watchlist_cards(self.user)), [f"tv-{self.show.id}"])
