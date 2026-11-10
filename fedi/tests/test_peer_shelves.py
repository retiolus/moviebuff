"""A peer's shelves, read out of the entries their account published."""

from datetime import timedelta

from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from fedi.models import FediRemoteActivity, FediRemoteActor
from fedi.shelves import peer_shelves
from moviebuff.shelves import WATCHED, WATCHING, WATCHLIST
from movies.models import Movie
from tv.models import TvShow

ACTOR_ID = "https://peer.example/actors/bob"


class PeerShelfTests(TestCase):
    def setUp(self):
        self.peer = FediRemoteActor.objects.create(
            id=ACTOR_ID, username="bob", host="peer.example", is_moviebuff=True
        )
        self.counter = 0

    def entry(self, obj, **extra):
        """Store one entry the way the inbox would have."""
        self.counter += 1
        ap_id = f"{ACTOR_ID}/act/{self.counter}"
        obj = {"id": f"{ACTOR_ID}/note/{self.counter}", "type": "Note", **obj}
        return FediRemoteActivity.objects.create(
            remote_actor=self.peer,
            ap_id=ap_id,
            type="Create",
            payload={"id": ap_id, "type": "Create", "object": obj},
            **extra,
        )

    def film(self, tmdb_id, title):
        return Movie.objects.create(
            tmdb_id=tmdb_id, title=title, tmdb_poster_path=f"/{tmdb_id}.jpg"
        )

    def series(self, tmdb_id, title):
        return TvShow.objects.create(
            tmdb_id=tmdb_id, title=title, tmdb_poster_path=f"/{tmdb_id}.jpg"
        )

    def watched_film(self, movie, *, day=None, rating=None):
        obj = {
            "content": "Watched it.",
            "movieAction": "watched",
            "movie": {"tmdb_id": movie.tmdb_id},
        }
        if day:
            obj["startTime"] = day
        if rating is not None:
            obj["rating"] = rating
        return self.entry(obj)

    def test_a_film_a_peer_watched_stands_on_their_watched_shelf(self):
        movie = self.film(1, "Gladiator")
        self.watched_film(movie)

        shelves = peer_shelves(self.peer)

        self.assertEqual([card["title"] for card in shelves[WATCHED]], ["Gladiator"])
        self.assertEqual(shelves[WATCHLIST], [])

    def test_a_film_a_peer_means_to_watch_stands_on_their_watchlist(self):
        movie = self.film(2, "Heat")
        self.entry(
            {
                "content": "Added to watchlist.",
                "movieAction": "watchlist",
                "movie": {"tmdb_id": movie.tmdb_id},
            }
        )

        shelves = peer_shelves(self.peer)

        self.assertEqual([card["title"] for card in shelves[WATCHLIST]], ["Heat"])
        self.assertEqual(shelves[WATCHED], [])

    def test_a_film_wished_for_and_then_watched_has_left_the_watchlist(self):
        movie = self.film(3, "Se7en")
        self.entry(
            {
                "content": "Added to watchlist.",
                "movieAction": "watchlist",
                "movie": {"tmdb_id": movie.tmdb_id},
            }
        )
        self.watched_film(movie)

        shelves = peer_shelves(self.peer)

        self.assertEqual([card["title"] for card in shelves[WATCHED]], ["Se7en"])
        self.assertEqual(shelves[WATCHLIST], [])

    def test_a_shelf_holds_a_title_once_however_often_it_was_watched(self):
        movie = self.film(4, "Alien")
        self.watched_film(movie)
        self.watched_film(movie)

        self.assertEqual(len(peer_shelves(self.peer)[WATCHED]), 1)

    def test_a_viewing_is_dated_by_the_day_it_says_rather_than_the_day_it_arrived(self):
        recent = self.film(5, "Recent")
        old = self.film(6, "Old")
        self.watched_film(old, day="2005-04-01T00:00:00+00:00")
        self.watched_film(recent, day="2024-04-01T00:00:00+00:00")

        watched = peer_shelves(self.peer)[WATCHED]

        self.assertEqual([card["title"] for card in watched], ["Recent", "Old"])
        self.assertEqual(watched[1]["when"].year, 2005)

    def test_a_grade_a_peer_gave_travels_with_the_card(self):
        movie = self.film(7, "Graded")
        self.watched_film(movie, rating=4.5)

        self.assertEqual(peer_shelves(self.peer)[WATCHED][0]["rating"], 4.5)

    def test_a_title_this_server_does_not_hold_cannot_be_drawn(self):
        self.entry(
            {
                "content": "Watched it.",
                "movieAction": "watched",
                "movie": {"tmdb_id": 999},
            }
        )

        self.assertEqual(peer_shelves(self.peer)[WATCHED], [])

    def test_a_reply_or_anything_unclassified_is_on_no_shelf(self):
        movie = self.film(8, "Mentioned")
        self.entry({"content": f"Thoughts about {movie.title}."})

        shelves = peer_shelves(self.peer)

        self.assertEqual(shelves[WATCHED], [])
        self.assertEqual(shelves[WATCHLIST], [])


class PeerTvShelfTests(PeerShelfTests):
    """A peer's entries on a show are read the same way, and roll up to the show."""

    def episode_entry(self, show, state, *, season=1, episode=1, day=None, stands=""):
        """One episode a peer ticked off, as the note their server publishes.

        ``state`` is the episode's own standing and ``stands`` the series' —
        two different things, and the shelf is about the second. A peer running
        older code sends only the first, which is why it is still what an entry
        without the second is read by.
        """
        extension = {
            "type": "episode",
            "tmdb_id": show.tmdb_id,
            "season_number": season,
            "episode_number": episode,
        }
        if stands:
            extension["stands"] = stands
        obj = {
            "content": "Watched it.",
            "watchState": state,
            "tv": extension,
            "tag": [{"type": "TVEpisode", "href": "https://peer.example/tv/1"}],
        }
        if day:
            obj["startTime"] = day
        return self.entry(obj)

    def test_a_show_a_peer_means_to_watch_stands_on_their_watchlist(self):
        show = self.series(100, "Severance")
        self.entry(
            {
                "content": "Want to watch Severance.",
                "watchState": "wishlist",
                "tv": {"type": "show", "tmdb_id": show.tmdb_id},
                "tag": [{"type": "TVShow", "href": "https://peer.example/tv/1"}],
            }
        )

        shelves = peer_shelves(self.peer)

        self.assertEqual([card["title"] for card in shelves[WATCHLIST]], ["Severance"])

    def test_every_episode_of_a_show_stands_as_the_one_show(self):
        show = self.series(101, "Shogun")
        self.episode_entry(show, "progress", episode=1)
        self.episode_entry(show, "progress", episode=2)

        shelves = peer_shelves(self.peer)

        # Two viewings, one series, one card — and on the shelf the word they carry
        # names. "Progress" is a run under way, which is a shelf of its own now.
        self.assertEqual([card["title"] for card in shelves[WATCHING]], ["Shogun"])
        self.assertEqual(shelves[WATCHED], [])

    def test_a_show_a_peer_finished_stands_among_what_they_have_seen(self):
        show = self.series(104, "Chernobyl")
        self.episode_entry(show, "complete", episode=1)

        shelves = peer_shelves(self.peer)

        self.assertEqual([card["title"] for card in shelves[WATCHED]], ["Chernobyl"])
        self.assertEqual(shelves[WATCHING], [])

    def test_a_show_watched_long_ago_rises_on_a_newly_watched_episode(self):
        show = self.series(102, "Older")
        recent = self.film(9, "Recent film")
        self.episode_entry(show, "complete", episode=1, day="2005-04-01T00:00:00+00:00")
        self.watched_film(recent, day=(timezone.now() - timedelta(days=2)).isoformat())
        self.assertEqual(
            [card["title"] for card in peer_shelves(self.peer)[WATCHED]],
            ["Recent film", "Older"],
        )

        self.episode_entry(show, "complete", episode=2, day=timezone.now().isoformat())

        self.assertEqual(
            [card["title"] for card in peer_shelves(self.peer)[WATCHED]],
            ["Older", "Recent film"],
        )

    def test_the_last_word_a_peer_said_is_the_shelf_it_stands_on(self):
        # Finished in 2005, an episode ticked off as a run today: their latest word
        # is what stands, and it says under way. Only their words reach us, so
        # taking them at the most recent one is all this server can honestly do.
        show = self.series(105, "Rewatched")
        self.episode_entry(show, "complete", episode=1, day="2005-04-01T00:00:00+00:00")

        self.episode_entry(show, "progress", episode=2, day=timezone.now().isoformat())

        shelves = peer_shelves(self.peer)
        self.assertEqual([card["title"] for card in shelves[WATCHING]], ["Rewatched"])
        self.assertEqual(shelves[WATCHED], [])

    def test_a_show_a_peer_dropped_stands_on_neither_shelf(self):
        show = self.series(103, "Dropped")
        self.episode_entry(show, "dropped")

        shelves = peer_shelves(self.peer)

        self.assertEqual(shelves[WATCHED], [])
        self.assertEqual(shelves[WATCHLIST], [])

    def test_an_evening_on_a_run_still_going_puts_the_series_under_way(self):
        # The shape a peer actually sends: an episode is atomic, so its own
        # standing is "complete" whatever the series is doing, and the series'
        # rides beside it. Read by the episode's alone, every peer who had seen
        # one episode of a series had that series filed among the finished.
        show = self.series(106, "Silo")
        self.episode_entry(show, "complete", episode=4, stands="progress")

        shelves = peer_shelves(self.peer)

        self.assertEqual([card["title"] for card in shelves[WATCHING]], ["Silo"])
        self.assertEqual(shelves[WATCHED], [])

    def test_an_episode_of_a_series_a_peer_gave_up_on_sits_on_neither_shelf(self):
        show = self.series(107, "Westworld")
        self.episode_entry(show, "complete", episode=2, stands="dropped")

        shelves = peer_shelves(self.peer)

        self.assertEqual(shelves[WATCHED], [])
        self.assertEqual(shelves[WATCHING], [])
        self.assertEqual(shelves[WATCHLIST], [])

    def test_the_episode_that_finished_a_series_stands_among_what_was_seen(self):
        show = self.series(108, "Chernobyl")
        self.episode_entry(show, "complete", episode=5, stands="complete")

        shelves = peer_shelves(self.peer)

        self.assertEqual([card["title"] for card in shelves[WATCHED]], ["Chernobyl"])
        self.assertEqual(shelves[WATCHING], [])


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class PeerShelfViewTests(TestCase):
    """A peer's shelf can be read as its entries, the way a member's can."""

    @classmethod
    def setUpTestData(cls):
        cls.peer = FediRemoteActor.objects.create(
            id=ACTOR_ID, username="bob", host="peer.example", is_moviebuff=True
        )
        cls.movie = Movie.objects.create(tmdb_id=98, title="Gladiator", tmdb_poster_path="/g.jpg")
        FediRemoteActivity.objects.create(
            remote_actor=cls.peer,
            ap_id=f"{ACTOR_ID}/act/1",
            type="Create",
            payload={
                "id": f"{ACTOR_ID}/act/1",
                "type": "Create",
                "object": {
                    "id": f"{ACTOR_ID}/note/1",
                    "type": "Note",
                    "content": "Watched Gladiator.",
                    "movieAction": "watched",
                    "movie": {"tmdb_id": 98},
                },
            },
        )

    def page(self, query):
        return self.client.get(
            reverse("remote_profile", args=["peer.example", "bob"]) + f"?{query}"
        ).content.decode()

    def test_a_peer_s_shelf_opens_on_its_posters(self):
        body = self.page("tab=watched")

        self.assertIn(f'data-item-key="movie-{self.movie.id}"', body)

    def test_a_peer_s_shelf_can_be_read_as_the_entries_behind_it(self):
        body = self.page("tab=watched&view=activity")

        self.assertNotIn(f'data-item-key="movie-{self.movie.id}"', body)
        self.assertIn('role="feed"', body)
        self.assertIn("shelf-bar-views", body)
        self.assertIn('href="?tab=watched"', body)
