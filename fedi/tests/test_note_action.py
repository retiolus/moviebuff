"""A note we publish says what it is a record of, rather than implying it."""

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone

from fedi.models import FediActivity
from fedi.services.movies import ACTION_FIELD, WATCHED, WATCHLIST
from fedi.services.notes import note_document
from movies.models import Movie, Watched, Watchlist


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class EmittedNoteTests(TestCase):
    def setUp(self):
        cache.clear()
        User = get_user_model()
        self.user = User.objects.create_user(username="alice", password="pwd")
        profile = self.user.userprofile
        profile.fedi_enabled = True
        profile.save()
        self.movie = Movie.objects.create(
            tmdb_id=1,
            title="The Movie",
            overview="Test",
            release_date="2020-01-01",
            tmdb_poster_path="https://img.example/movie.jpg",
        )

    def _last_note(self) -> dict:
        return FediActivity.objects.order_by("-id").first().payload["object"]

    def test_a_viewing_says_what_it_is(self):
        Watched.objects.create(
            user=self.user, movie=self.movie, watched_date=timezone.now()
        )
        self.assertEqual(self._last_note()[ACTION_FIELD], WATCHED)

    def test_a_watchlist_entry_says_what_it_is(self):
        Watchlist.objects.create(user=self.user, movie=self.movie)
        self.assertEqual(self._last_note()[ACTION_FIELD], WATCHLIST)

    def test_the_sentence_still_says_it_too(self):
        # A server that does not run MovieBuff renders `content` and nothing
        # else; the field above is an addition to it, never a replacement.
        Watchlist.objects.create(user=self.user, movie=self.movie)
        self.assertIn("watchlist", self._last_note()["content"].lower())

    def test_the_term_is_declared_where_a_peer_will_look_for_it(self):
        Watchlist.objects.create(user=self.user, movie=self.movie)
        document = note_document(self._last_note())
        vocabulary = document["@context"][1]
        self.assertEqual(vocabulary[ACTION_FIELD], f"moviebuff:{ACTION_FIELD}")
