from io import StringIO

from django.core.management import call_command
from django.test import TestCase, override_settings

from fedi.models import FediRemoteActivity, FediRemoteActor, FediRemoteReview
from movies.models import Movie

ACTOR_ID = "https://peer.example/actors/bob"


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class BackfillRemoteReviewsTests(TestCase):
    """Everything received before there was somewhere to file it must still land."""

    def setUp(self):
        self.remote_actor = FediRemoteActor.objects.create(
            id=ACTOR_ID, username="bob", host="peer.example", is_moviebuff=True
        )
        self.movie = Movie.objects.create(
            tmdb_id=98,
            imdb_id="tt0172495",
            title="Gladiator",
            overview="A general turned gladiator.",
            release_date="2000-05-01",
            tmdb_poster_path="/poster.jpg",
        )

    def _store(self, ap_id, obj):
        FediRemoteActivity.objects.create(
            remote_actor=self.remote_actor,
            ap_id=ap_id,
            type="Create",
            payload={"id": ap_id, "type": "Create", "object": obj},
        )

    def _note(self, note_id, **overrides):
        obj = {
            "id": note_id,
            "type": "Note",
            "url": note_id,
            "content": "Watched a movie.",
            "movie": {"tmdb_id": 98},
            "rating": 4.0,
            "review": "Still holds up.",
        }
        obj.update(overrides)
        return obj

    def test_a_viewing_stored_before_the_feature_is_filed(self):
        self._store("https://peer.example/act/1", self._note("https://peer.example/notes/1"))

        out = StringIO()
        call_command("backfill_remote_reviews", stdout=out)

        entry = FediRemoteReview.objects.get()
        self.assertEqual(entry.movie, self.movie)
        self.assertEqual(entry.rating, 4.0)
        self.assertIn("1 filed against a movie", out.getvalue())

    def test_a_bare_note_is_filed_for_whom_its_activity_was_addressed(self):
        FediRemoteActivity.objects.create(
            remote_actor=self.remote_actor,
            ap_id="https://peer.example/act/9",
            type="Create",
            payload={
                "id": "https://peer.example/act/9",
                "type": "Create",
                "to": [f"{ACTOR_ID}/followers"],
                "object": self._note("https://peer.example/notes/9"),
            },
        )

        call_command("backfill_remote_reviews", stdout=StringIO())

        self.assertEqual(FediRemoteReview.objects.get().audience, "followers")

    def test_running_it_twice_files_the_same_viewing_once(self):
        self._store("https://peer.example/act/1", self._note("https://peer.example/notes/1"))

        call_command("backfill_remote_reviews", stdout=StringIO())
        call_command("backfill_remote_reviews", stdout=StringIO())

        self.assertEqual(FediRemoteReview.objects.count(), 1)

    def test_the_latest_edit_of_a_note_wins(self):
        note_id = "https://peer.example/notes/1"
        self._store("https://peer.example/act/1", self._note(note_id))
        self._store("https://peer.example/act/2", self._note(note_id, rating=1.0, review="No."))

        call_command("backfill_remote_reviews", stdout=StringIO())

        entry = FediRemoteReview.objects.get()
        self.assertEqual(entry.rating, 1.0)
        self.assertEqual(entry.review, "No.")

    def test_another_peer_can_be_left_alone(self):
        self._store("https://peer.example/act/1", self._note("https://peer.example/notes/1"))

        call_command("backfill_remote_reviews", host="elsewhere.example", stdout=StringIO())

        self.assertFalse(FediRemoteReview.objects.exists())
