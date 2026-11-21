import uuid
from unittest.mock import MagicMock, patch

import requests
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from fedi.models import FediFollowing, FediRemoteActor
from fedi.services.remote_sync import record_remote_activity
from movies.models import Movie
from tv.models import TvShow


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class FeedLinksLocalTests(TestCase):
    """A followed peer's entry, once ingested, is linked to our own page.

    The subject is created locally when the entry arrives; the feed must then
    send a click to that page and not off to the server that published it.
    """

    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.viewer = User.objects.create_user(username="alice", password="pwd")
        p = cls.viewer.userprofile
        p.fedi_enabled = True
        p.save()
        cls.actor = cls.viewer.fediactor

        cls.remote = FediRemoteActor.objects.create(
            id="https://remote/actors/bob",
            username="bob",
            host="remote",
            is_moviebuff=True,
        )
        FediFollowing.objects.create(
            actor=cls.actor,
            remote_actor_id=cls.remote.id,
            state=FediFollowing.ACCEPTED,
        )

    def _ingest(self, obj):
        activity = {
            "id": f"https://remote/activity/{uuid.uuid4()}",
            "type": "Create",
            "actor": self.remote.id,
            "object": obj,
        }
        record_remote_activity(self.remote.id, activity)

    def _feed_html(self):
        self.client.force_login(self.viewer)
        return self.client.get(reverse("subscribed_timeline")).content.decode()

    @patch("fedi.services.movies.TMDbConnector")
    def test_movie_card_links_local_page(self, MockConn):
        inst = MagicMock()
        inst.get_movie_details.return_value = {
            "id": 999,
            "title": "Something",
            "overview": "plot",
            "release_date": "2020-05-01",
            "poster_path": "/x.jpg",
        }
        MockConn.return_value = inst
        self._ingest(
            {
                "id": "https://remote/notes/m1",
                "type": "Note",
                "content": "Watched",
                "url": "https://remote/notes/m1",
                "movie": {"tmdb_id": 999, "imdb_id": "tt0000999"},
                "tag": [
                    {
                        "type": "Movie",
                        "href": "https://remote/movies/details/42",
                        "name": "Something (2020)",
                    }
                ],
                "movieAction": "watched",
                "rating": 4.0,
                "review": "great",
            }
        )
        movie = Movie.objects.get(tmdb_id=999)
        html = self._feed_html()
        self.assertIn(f'href="/movies/details/{movie.id}/"', html)
        self.assertNotIn("remote/movies/details/42", html)

    @patch("fedi.services.movies.TMDbConnector")
    def test_a_film_tmdb_cannot_vouch_for_is_not_catalogued_and_the_post_still_shows(
        self, MockConn
    ):
        MockConn.return_value.get_movie_details.side_effect = requests.ConnectionError("offline")
        self._ingest(
            {
                "id": "https://remote/notes/m2",
                "type": "Note",
                "content": "Watched",
                "url": "https://remote/notes/m2",
                "movie": {"tmdb_id": 999, "imdb_id": "tt0000999"},
                "tag": [
                    {
                        "type": "Movie",
                        "href": "https://remote/movies/details/42",
                        "name": "Something (2020)",
                    }
                ],
                "movieAction": "watched",
                "rating": 4.0,
                "review": "great",
            }
        )
        self.assertFalse(Movie.objects.exists())
        self.assertIn("great", self._feed_html())

    @patch("tv.services.catalogue.TMDbConnector")
    @patch("fedi.services.movies.TMDbConnector")
    def test_show_card_links_local_page(self, MockMovieConn, MockTvConn):
        MockMovieConn.side_effect = Exception("offline")
        inst = MagicMock()
        inst.get_tv_details.return_value = {
            "name": "Breaking Bad",
            "overview": "chem",
            "first_air_date": "2008-01-20",
            "original_language": "en",
            "poster_path": "/bb.jpg",
            "vote_average": 8.9,
            "vote_count": 100,
            "seasons": [{"season_number": 1, "name": "Season 1", "episode_count": 7}],
            "external_ids": {"imdb_id": "tt0903747"},
        }
        MockTvConn.return_value = inst
        self._ingest(
            {
                "id": "https://remote/notes/t1",
                "type": "Note",
                "content": "Watched Breaking Bad",
                "url": "https://remote/notes/t1",
                "tv": {"type": "show", "tmdb_id": 1396},
                "tag": [
                    {"type": "TVShow", "href": "https://remote/tv/show/7", "name": "Breaking Bad"}
                ],
                "watchState": "complete",
                "rating": 4.5,
                "review": "peak",
            }
        )
        show = TvShow.objects.get(tmdb_id=1396)
        html = self._feed_html()
        self.assertIn(f'href="{show.get_absolute_url()}"', html)
        self.assertNotIn("remote/tv/show/7", html)
