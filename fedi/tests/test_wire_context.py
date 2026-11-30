"""What a document says it means, wherever this server publishes one.

A property no context defines is dropped by a peer normalizing to JSON-LD.
"""

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone

from fedi.models import FediActivity
from fedi.services.notes import note_document
from fedi.utils import AP_CONTEXT
from movies.models import Movie
from movies.tests.factories import destroyed, logged
from tv.models import TvShow
from tv.services.watchlist import set_watchlist

AS2_TERMS = frozenset(
    {
        "id",
        "type",
        "attributedTo",
        "url",
        "to",
        "cc",
        "content",
        "published",
        "updated",
        "startTime",
        "tag",
        "attachment",
        "inReplyTo",
        "likes",
        "shares",
        "replies",
    }
)


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class WireContextTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user(username="alice", password="pwd")
        profile = cls.user.userprofile
        profile.fedi_enabled = True
        profile.save()
        cls.movie = Movie.objects.create(
            tmdb_id=152601,
            title="Her",
            overview="A lonely writer.",
            release_date="2013-12-18",
            tmdb_poster_path="/her.jpg",
        )
        cls.show = TvShow.objects.create(tmdb_id=95396, title="Severance")

    def last_activity(self) -> dict:
        return FediActivity.objects.order_by("-id").first().payload

    def vocabulary(self, document: dict) -> dict:
        return next(part for part in document["@context"] if isinstance(part, dict))

    def assertDeclaresWhatItUses(self, note: dict, context: dict):
        invented = set(note) - AS2_TERMS
        self.assertTrue(invented, "the note under test uses no term of ours")
        self.assertEqual(invented - set(context), set())

    def test_a_film_entry_declares_every_term_it_uses(self):
        logged(
            user=self.user,
            movie=self.movie,
            watched_date=timezone.now(),
            rating=3.5,
            review="Still thinking about it.",
        )
        payload = self.last_activity()

        self.assertDeclaresWhatItUses(payload["object"], self.vocabulary(payload))

    def test_a_show_entry_declares_every_term_it_uses(self):
        # ``tv`` and ``watchState`` must be declared in a context, or a peer normalizing to JSON-
        # LD drops them.
        set_watchlist(self.user, self.show)
        payload = self.last_activity()

        self.assertDeclaresWhatItUses(payload["object"], self.vocabulary(payload))

    def test_its_hashtags_are_declared(self):
        logged(user=self.user, movie=self.movie, watched_date=timezone.now(), rating=4.0)
        payload = self.last_activity()

        self.assertIn("Hashtag", {tag["type"] for tag in payload["object"]["tag"]})
        self.assertEqual(self.vocabulary(payload)["Hashtag"], "as:Hashtag")

    def test_the_entry_itself_is_declared(self):
        set_watchlist(self.user, self.show)
        context = self.vocabulary(self.last_activity())

        for term in ("relatedWith", "withRegardTo", "status", "value", "best", "worst"):
            self.assertIn(term, context)

    def test_the_note_served_alone_says_what_the_activity_said(self):
        logged(user=self.user, movie=self.movie, watched_date=timezone.now())
        payload = self.last_activity()

        self.assertEqual(note_document(payload["object"])["@context"], payload["@context"])

    def test_every_document_carries_the_one_context(self):
        logged(user=self.user, movie=self.movie, watched_date=timezone.now())

        self.assertEqual(self.last_activity()["@context"], AP_CONTEXT)

    def test_a_withdrawal_carries_it_too(self):
        watched = logged(user=self.user, movie=self.movie, watched_date=timezone.now())
        destroyed(watched)
        payload = self.last_activity()

        self.assertEqual(payload["type"], "Delete")
        self.assertEqual(payload["@context"], AP_CONTEXT)
