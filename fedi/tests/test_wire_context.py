"""What a document says it means, wherever this server publishes one.

A property no context defines is a property a peer normalizing the document into
JSON-LD drops, and everything a mark records travels in properties of ours. The
activity used to carry the bare ActivityStreams context while the note inside it
named a film, a grade and a standing; the note served under its own id declared
four of those terms and never heard of the other two. One context, shared, is
what keeps that from happening again.
"""

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone

from fedi.models import FediActivity
from fedi.services.notes import note_document
from fedi.utils import AP_CONTEXT
from movies.models import Movie, Watched
from tv.models import TvShelf, TvShow

# The terms a note of ours uses that ActivityStreams 2.0 already defines, and
# that the context it names first therefore covers. Everything else on a note is
# this server's own and has to be declared.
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
    def setUp(self):
        cache.clear()
        self.user = get_user_model().objects.create_user(username="alice", password="pwd")
        profile = self.user.userprofile
        profile.fedi_enabled = True
        profile.save()
        self.movie = Movie.objects.create(
            tmdb_id=152601,
            title="Her",
            overview="A lonely writer.",
            release_date="2013-12-18",
            tmdb_poster_path="/her.jpg",
        )
        self.show = TvShow.objects.create(tmdb_id=95396, title="Severance")

    def last_activity(self) -> dict:
        return FediActivity.objects.order_by("-id").first().payload

    def vocabulary(self, document: dict) -> dict:
        return next(part for part in document["@context"] if isinstance(part, dict))

    def assertDeclaresWhatItUses(self, note: dict, context: dict):
        invented = set(note) - AS2_TERMS
        self.assertTrue(invented, "the note under test uses no term of ours")
        self.assertEqual(invented - set(context), set())

    def test_a_film_mark_declares_every_term_it_uses(self):
        Watched.objects.create(
            user=self.user,
            movie=self.movie,
            watched_date=timezone.now(),
            rating=3.5,
            review="Still thinking about it.",
        )
        payload = self.last_activity()

        self.assertDeclaresWhatItUses(payload["object"], self.vocabulary(payload))

    def test_a_show_mark_declares_every_term_it_uses(self):
        # ``tv`` and ``watchState`` were declared in no context at all: the note
        # said what it was about in words nothing on the wire defined.
        TvShelf.objects.create(user=self.user, show=self.show, state=TvShelf.WATCHLIST)
        payload = self.last_activity()

        self.assertDeclaresWhatItUses(payload["object"], self.vocabulary(payload))

    def test_the_mark_itself_is_declared(self):
        TvShelf.objects.create(user=self.user, show=self.show, state=TvShelf.WATCHLIST)
        context = self.vocabulary(self.last_activity())

        for term in ("relatedWith", "withRegardTo", "status", "value", "best", "worst"):
            self.assertIn(term, context)

    def test_the_note_served_alone_says_what_the_activity_said(self):
        # The same note twice: read inside the delivery, or fetched at its own
        # address by a server that came across it later.
        Watched.objects.create(user=self.user, movie=self.movie, watched_date=timezone.now())
        payload = self.last_activity()

        self.assertEqual(note_document(payload["object"])["@context"], payload["@context"])

    def test_every_document_carries_the_one_context(self):
        Watched.objects.create(user=self.user, movie=self.movie, watched_date=timezone.now())

        self.assertEqual(self.last_activity()["@context"], AP_CONTEXT)

    def test_a_withdrawal_carries_it_too(self):
        watched = Watched.objects.create(
            user=self.user, movie=self.movie, watched_date=timezone.now()
        )
        watched.delete()
        payload = self.last_activity()

        self.assertEqual(payload["type"], "Delete")
        self.assertEqual(payload["@context"], AP_CONTEXT)
