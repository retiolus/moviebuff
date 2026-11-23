import time

from django.test import TestCase, override_settings
from django.urls import reverse

from fedi.models import FediRemoteActivity, FediRemoteActor, FediRemoteReview
from fedi.services.remote_sync import forget_remote_object, record_remote_activity
from movies.models import Movie

ACTOR_ID = "https://peer.example/actors/bob"
NOTE_ID = "https://peer.example/notes/1"


def note(**overrides):
    """Return the Note a MovieBuff peer publishes for a graded viewing."""
    obj = {
        "id": NOTE_ID,
        "type": "Note",
        "url": NOTE_ID,
        "content": 'Watched <a href="https://peer.example/movies/details/4/">Gladiator (2000)</a>.',
        "movie": {"tmdb_id": 98, "imdb_id": "tt0172495"},
        "rating": 4.0,
        "review": "Still holds up.",
        "published": "2026-08-10T12:00:00+00:00",
        "startTime": "2010-08-10T00:00:00+00:00",
    }
    obj.update(overrides)
    return obj


def activity(obj, *, ap_id="https://peer.example/act/1", type_="Create"):
    return {
        "@context": ["https://www.w3.org/ns/activitystreams"],
        "id": ap_id,
        "type": type_,
        "actor": ACTOR_ID,
        "object": obj,
    }


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class RemoteReviewIngestionTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.remote_actor = FediRemoteActor.objects.create(
            id=ACTOR_ID,
            username="bob",
            display_name="Bob",
            host="peer.example",
            is_moviebuff=True,
        )
        # Complete on purpose: an incomplete movie sends the resolver to TMDB.
        cls.movie = Movie.objects.create(
            tmdb_id=98,
            imdb_id="tt0172495",
            title="Gladiator",
            overview="A general turned gladiator.",
            release_date="2000-05-01",
            tmdb_poster_path="/poster.jpg",
        )

    def test_a_graded_viewing_is_filed_against_the_local_movie(self):
        record_remote_activity(ACTOR_ID, activity(note()))

        entry = FediRemoteReview.objects.get()
        self.assertEqual(entry.movie, self.movie)
        self.assertEqual(entry.remote_actor, self.remote_actor)
        self.assertEqual(entry.rating, 4.0)
        self.assertEqual(entry.review, "Still holds up.")
        self.assertEqual(str(entry.watched_date), "2010-08-10")
        self.assertEqual(entry.url, NOTE_ID)

    def test_the_language_a_peer_labelled_the_words_with_is_kept(self):
        for labels, kept in (
            ({"contentMap": {"fr-CA": "Vu."}}, "fr"),
            ({"contentMap": {"und": "Vu."}}, ""),
            ({}, ""),
            ({"contentMap": {"fr": "Vu."}, "review": "", "rating": 4.0}, ""),
        ):
            with self.subTest(labels=labels):
                record_remote_activity(ACTOR_ID, activity(note(**labels)))
                self.assertEqual(FediRemoteReview.objects.get().language, kept)

    def test_an_edit_replaces_the_entry_instead_of_adding_one(self):
        record_remote_activity(ACTOR_ID, activity(note()))
        record_remote_activity(
            ACTOR_ID,
            activity(
                note(rating=2.0, review="Changed my mind."),
                ap_id="https://peer.example/act/2",
                type_="Update",
            ),
        )

        entry = FediRemoteReview.objects.get()
        self.assertEqual(entry.rating, 2.0)
        self.assertEqual(entry.review, "Changed my mind.")

    def test_an_edit_that_empties_the_review_drops_it(self):
        record_remote_activity(ACTOR_ID, activity(note()))
        stripped = note()
        del stripped["rating"]
        stripped["review"] = ""
        record_remote_activity(
            ACTOR_ID,
            activity(stripped, ap_id="https://peer.example/act/2", type_="Update"),
        )

        self.assertFalse(FediRemoteReview.objects.exists())

    def test_a_deleted_note_takes_its_review_with_it(self):
        record_remote_activity(ACTOR_ID, activity(note()))
        forget_remote_object(ACTOR_ID, NOTE_ID)

        self.assertFalse(FediRemoteReview.objects.exists())

    def test_an_edit_from_the_author_spelled_with_a_slash_replaces_the_review(self):
        record_remote_activity(ACTOR_ID, activity(note()))
        FediRemoteActor.objects.create(id=f"{ACTOR_ID}/", username="bob", host="peer.example")

        record_remote_activity(
            f"{ACTOR_ID}/",
            activity(
                note(review="Changed my mind."), ap_id="https://peer.example/act/2", type_="Update"
            ),
        )

        self.assertEqual(FediRemoteReview.objects.get().review, "Changed my mind.")

    def test_a_delete_spelling_its_author_with_a_slash_takes_the_post_down(self):
        # Takahē writes an actor with a slash on the end; a boost files the post it passes on
        # without one.
        record_remote_activity(ACTOR_ID, activity(note()))

        forget_remote_object(f"{ACTOR_ID}/", NOTE_ID)

        self.assertFalse(FediRemoteReview.objects.exists())
        self.assertFalse(FediRemoteActivity.objects.exists())

    def test_a_note_about_no_movie_is_not_a_review(self):
        anonymous = note()
        del anonymous["movie"]
        record_remote_activity(ACTOR_ID, activity(anonymous))

        self.assertFalse(FediRemoteReview.objects.exists())

    def test_a_watchlist_note_is_not_a_review(self):
        added = note(content="Added a movie to watchlist")
        del added["rating"]
        del added["review"]
        record_remote_activity(ACTOR_ID, activity(added))

        self.assertFalse(FediRemoteReview.objects.exists())

    def test_a_grade_off_the_scale_is_refused(self):
        record_remote_activity(ACTOR_ID, activity(note(rating=9000, review="")))

        self.assertFalse(FediRemoteReview.objects.exists())

    def test_a_grade_off_the_scale_does_not_void_the_text(self):
        record_remote_activity(ACTOR_ID, activity(note(rating="not a grade")))

        entry = FediRemoteReview.objects.get()
        self.assertIsNone(entry.rating)
        self.assertEqual(entry.review, "Still holds up.")


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class MoviePageFederatedReviewTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        FediRemoteActor.objects.create(
            id=ACTOR_ID,
            username="bob",
            display_name="Bob",
            host="peer.example",
            is_moviebuff=True,
        )
        cls.movie = Movie.objects.create(
            tmdb_id=98,
            imdb_id="tt0172495",
            title="Gladiator",
            overview="A general turned gladiator.",
            release_date="2000-05-01",
            original_language="en",
            budget="103000000",
            runtime="155",
            tmdb_vote_average=8.2,
            tmdb_vote_count=17000,
            tmdb_poster_path="/poster.jpg",
            last_updated=int(time.time()),
        )
        record_remote_activity(ACTOR_ID, activity(note()))

    def test_the_movie_page_shows_what_a_peer_wrote(self):
        response = self.client.get(reverse("movie_details", args=[self.movie.id]))

        self.assertContains(response, "Still holds up.")
        self.assertContains(response, "@bob@peer.example")
        self.assertContains(response, reverse("remote_profile", args=["peer.example", "bob"]))

    def test_a_grade_with_nothing_written_under_it_is_not_a_review(self):
        FediRemoteReview.objects.update(review="")

        response = self.client.get(reverse("movie_details", args=[self.movie.id]))

        self.assertNotContains(response, "@bob@peer.example")
        self.assertContains(response, "No one has reviewed this movie yet")
        self.assertEqual(response.context["fedi_rating_count"], 1)

    def test_the_movie_page_averages_what_peers_graded(self):
        response = self.client.get(reverse("movie_details", args=[self.movie.id]))

        self.assertEqual(response.context["fedi_rating_average"], 4.0)
        self.assertEqual(response.context["fedi_rating_count"], 1)

    def test_a_peers_average_counts_an_account_once(self):
        # A rewatch is another note by the same account; only its latest grade may weigh on the
        # average.
        rewatch = note(
            id="https://peer.example/notes/2",
            url="https://peer.example/notes/2",
            rating=2.0,
            published="2026-08-11T12:00:00+00:00",
        )
        record_remote_activity(ACTOR_ID, activity(rewatch, ap_id="https://peer.example/act/2"))

        response = self.client.get(reverse("movie_details", args=[self.movie.id]))

        self.assertEqual(response.context["fedi_rating_average"], 2.0)
        self.assertEqual(response.context["fedi_rating_count"], 1)
