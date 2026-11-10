from io import StringIO
from unittest.mock import patch

import requests
from django.core.management import call_command
from django.test import TestCase, override_settings

from fedi.models import FediRemoteActivity, FediRemoteActor, FediRemoteReview
from fedi.services.movies import upsert_remote_review
from movies.models import Movie, MovieAlias, MovieExternalId

ACTOR_ID = "https://peer.example/actors/bob"
GODFATHER = "https://neodb.social/movie/the-godfather"
MAL = "https://myanimelist.net/anime/199"


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class BackfillRemoteReviewsTests(TestCase):
    """Everything received before there was somewhere to file it must still land."""

    @classmethod
    def setUpTestData(cls):
        cls.remote_actor = FediRemoteActor.objects.create(
            id=ACTOR_ID, username="bob", host="peer.example", is_moviebuff=True
        )
        cls.movie = Movie.objects.create(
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
        self.assertIn("1 filed against a title", out.getvalue())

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

    def test_tmdb_not_answering_is_counted_and_the_rest_filed(self):
        self._store("https://peer.example/act/1", self._note("https://peer.example/notes/1"))
        unknown = self._note("https://peer.example/notes/2", movie={"tmdb_id": 1398})
        self._store("https://peer.example/act/2", unknown)
        out = StringIO()

        with patch("fedi.services.movies.TMDbConnector") as connector:
            connector.return_value.get_movie_details.side_effect = requests.ConnectionError()
            call_command("backfill_remote_reviews", fetch=True, stdout=out)

        self.assertEqual(FediRemoteReview.objects.get().movie, self.movie)
        self.assertIn("1 waiting on TMDB or a server to answer", out.getvalue())

    # A row stored before a post had to be its sender's own

    def forged_row(self):
        """A row whose note names another server's address and film, as old rows may."""
        self._store(
            "https://peer.example/act/9",
            self._note(
                "https://neodb.social/notes/9",
                movie={"tmdb_id": 98, "external_resources": [{"url": MAL}]},
                tag=[{"type": "Movie", "href": GODFATHER, "name": "The Godfather"}],
            ),
        )

    def test_a_note_that_is_not_its_senders_own_is_left_alone(self):
        for fetch in (False, True):
            with self.subTest(fetch=fetch):
                FediRemoteActivity.objects.all().delete()
                self.forged_row()
                out = StringIO()

                with patch("fedi.services.movies.fetch_ap_object") as read:
                    call_command("backfill_remote_reviews", fetch=fetch, stdout=out)

                read.assert_not_called()
                self.assertFalse(MovieAlias.objects.exists())
                self.assertFalse(MovieExternalId.objects.exists())
                self.assertFalse(FediRemoteReview.objects.exists())
                self.assertIn("1 not their sender's", out.getvalue())

    def test_a_note_attributed_to_somebody_else_is_left_alone(self):
        self._store(
            "https://peer.example/act/9",
            self._note(
                "https://peer.example/notes/9",
                attributedTo="https://peer.example/actors/carol",
            ),
        )

        call_command("backfill_remote_reviews", fetch=True, stdout=StringIO())

        self.assertFalse(FediRemoteReview.objects.exists())

    def test_its_true_author_can_still_file_under_that_address(self):
        self.forged_row()
        call_command("backfill_remote_reviews", fetch=True, stdout=StringIO())
        author = FediRemoteActor.objects.create(
            id="https://neodb.social/users/bob", username="bob", host="neodb.social"
        )

        filed = upsert_remote_review(
            author, self._note("https://neodb.social/notes/9", attributedTo=author.id)
        )

        self.assertEqual(filed.remote_actor, author)

    def test_a_run_that_may_not_fetch_drops_no_entry_it_cannot_resolve(self):
        note_id = "https://peer.example/notes/1"
        self._store("https://peer.example/act/1", self._note(note_id))
        call_command("backfill_remote_reviews", stdout=StringIO())
        self._store("https://peer.example/act/2", self._note(note_id, movie={"tmdb_id": 555}))

        with patch("fedi.services.movies.TMDbConnector") as connector:
            call_command("backfill_remote_reviews", stdout=StringIO())

        connector.return_value.get_movie_details.assert_not_called()
        self.assertEqual(FediRemoteReview.objects.get().movie, self.movie)
