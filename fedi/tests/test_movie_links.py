from unittest.mock import patch

from django.test import TestCase, override_settings
from django.urls import reverse

from fedi.models import FediRemoteActivity, FediRemoteActor
from fedi.utils_remote import (
    local_movie_id,
    local_movie_id_in,
    localize_movie_links,
)
from movies.models import Movie


@override_settings(ACTIVITYPUB_DOMAIN="https://example.com")
class LocalMovieIdTests(TestCase):
    """A film id only means something on the server that issued it."""

    def test_reads_the_id_out_of_our_own_url(self):
        self.assertEqual(local_movie_id("https://example.com/movies/details/12/"), 12)

    def test_reads_the_id_out_of_a_relative_path(self):
        self.assertEqual(local_movie_id("/movies/details/12/"), 12)

    def test_ignores_a_film_url_served_by_another_instance(self):
        self.assertIsNone(local_movie_id("https://peer.example/movies/details/12/"))

    def test_ignores_a_url_that_is_not_a_film_page(self):
        self.assertIsNone(local_movie_id("https://example.com/notes/12"))

    def test_ignores_a_path_that_only_contains_a_film_url(self):
        # Anchored on purpose: a note id that happens to embed the pattern is
        # not a film page.
        self.assertIsNone(local_movie_id("https://example.com/x/movies/details/12/"))


@override_settings(ACTIVITYPUB_DOMAIN="https://example.com")
class LocalMovieIdInTests(TestCase):
    def test_finds_the_film_our_own_note_links_to(self):
        html = 'Watched <a href="https://example.com/movies/details/7/">Solaris</a>.'
        self.assertEqual(local_movie_id_in(html), 7)

    def test_a_peers_note_names_no_film_of_ours(self):
        html = 'Watched <a href="https://peer.example/movies/details/7/">Solaris</a>.'
        self.assertIsNone(local_movie_id_in(html))

    def test_no_links_at_all(self):
        self.assertIsNone(local_movie_id_in("Watched something"))
        self.assertIsNone(local_movie_id_in(None))


class LocalizeMovieLinksTests(TestCase):
    def test_a_peers_film_link_points_here_instead(self):
        html = 'Watched <a href="https://peer.example/movies/details/7/">Solaris</a>.'
        self.assertEqual(
            localize_movie_links(html, "/movies/details/3/"),
            'Watched <a href="/movies/details/3/">Solaris</a>.',
        )

    def test_other_links_are_left_alone(self):
        html = 'See <a href="https://peer.example/notes/abc">the note</a>.'
        self.assertEqual(localize_movie_links(html, "/movies/details/3/"), html)

    def test_nothing_to_point_at_leaves_the_html_untouched(self):
        html = 'Watched <a href="https://peer.example/movies/details/7/">Solaris</a>.'
        self.assertEqual(localize_movie_links(html, ""), html)


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class RemoteProfileMovieLinkTests(TestCase):
    """A viewing read from a peer must be readable without leaving this server."""

    def setUp(self):
        self.actor_id = "https://peer.example/actors/bob"
        self.remote_actor = FediRemoteActor.objects.create(
            id=self.actor_id, username="bob", host="peer.example"
        )
        self.movie = Movie.objects.create(
            tmdb_id=98,
            title="Gladiator",
            overview="A general turned gladiator.",
            release_date="2000-05-01",
            tmdb_poster_path="/poster.jpg",
        )

    def _publish(self, obj):
        payload = {
            "@context": ["https://www.w3.org/ns/activitystreams"],
            "id": "https://peer.example/act/1",
            "type": "Create",
            "actor": self.actor_id,
            "object": obj,
        }
        FediRemoteActivity.objects.create(
            remote_actor=self.remote_actor,
            ap_id=payload["id"],
            type="Create",
            payload=payload,
        )

    def _render(self):
        with patch("fedi.views.is_moviebuff_actor", return_value=True), patch(
            "fedi.views.discover_actor"
        ) as discover, patch("fedi.views._queue"):
            discover.return_value = (
                self.actor_id,
                {"id": self.actor_id, "preferredUsername": "bob"},
                "bob",
                "",
            )
            return self.client.get(
                reverse("remote_profile", args=["peer.example", "bob"])
            )

    def test_the_film_link_in_a_peers_note_points_at_our_own_page(self):
        self._publish(
            {
                "id": "https://peer.example/note/1",
                "type": "Note",
                "url": "https://peer.example/note/1",
                "content": (
                    'Watched <a href="https://peer.example/movies/details/4/">'
                    "Gladiator (2000)</a> on 2010-08-10."
                ),
                "movie": {"tmdb_id": 98},
            }
        )
        response = self._render()
        page = reverse("movie_details", args=[self.movie.id])
        self.assertContains(response, f'href="{page}"')
        self.assertNotContains(response, "peer.example/movies/details/4/")

    def test_a_peers_film_id_never_names_a_film_of_ours(self):
        # No ``movie`` extension to match on: the id in the peer's own URL must
        # not be read as if it were ours, or the page shows another film.
        other = Movie.objects.create(
            tmdb_id=1,
            title="Something Else Entirely",
            overview="",
            tmdb_poster_path="",
        )
        self._publish(
            {
                "id": "https://peer.example/note/2",
                "type": "Note",
                "url": "https://peer.example/note/2",
                "content": (
                    f'Watched <a href="https://peer.example/movies/details/{other.id}/">'
                    "Gladiator (2000)</a>."
                ),
            }
        )
        response = self._render()
        self.assertNotContains(response, "Something Else Entirely")
