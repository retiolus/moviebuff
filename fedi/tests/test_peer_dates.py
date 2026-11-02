"""A date a peer writes is kept only as one the database can give back.

PostgreSQL stores a moment past 9999 in UTC that no Python datetime can be read
back as: every page drawing the row would fail on it, for every visitor, and the
ORM could not even load the row to delete it. SQLite refuses it on the way in.
A well-formed but impossible date (``2026-02-30``) is no date either, never an
error stopping the delivery or the outbox walk carrying it.
"""

import uuid
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from fedi.cards import note_moment
from fedi.models import FediActivity, FediRemoteActor, FediRemoteReview, FediReply
from fedi.services import refresher
from fedi.services.remote_sync import record_remote_activity
from fedi.services.replies import ingest_reply
from fedi.services.tv import upsert_remote_tv_review
from fedi.tests.test_remote_reviews import ACTOR_ID, activity, note
from fedi.tests.test_remote_state import _fake_get
from movies.models import Movie
from tv.models import FediRemoteTvReview, TvShow

PUBLIC = "https://www.w3.org/ns/activitystreams#Public"
PAST_ANY_DATABASE = "9999-12-31T23:59:59-15:00"
IMPOSSIBLE = "2026-02-30T10:00:00+00:00"
UNKEEPABLE = (PAST_ANY_DATABASE, "0001-01-01T00:00:00+15:00", IMPOSSIBLE)
BOB = "https://peer.example/users/bob"


class Peers(TestCase):
    def setUp(self):
        self.peer = FediRemoteActor.objects.create(
            id=ACTOR_ID, username="bob", display_name="Bob", host="peer.example", is_moviebuff=True
        )
        self.movie = Movie.objects.create(
            tmdb_id=98,
            imdb_id="tt0172495",
            title="Gladiator",
            overview="A general turned gladiator.",
            release_date="2000-05-01",
            tmdb_poster_path="/poster.jpg",
        )
        self.show = TvShow.objects.create(tmdb_id=1396, title="Breaking Bad")
        alice = get_user_model().objects.create_user("alice", password="pwd")
        alice.userprofile.fedi_enabled = True
        alice.userprofile.save()
        self.note_uuid = uuid.uuid4()
        self.note_id = f"https://example.com/notes/{self.note_uuid}"
        FediActivity.objects.create(
            actor=alice.fediactor,
            ap_id=f"https://example.com/activities/{uuid.uuid4()}",
            type="Create",
            payload={
                "type": "Create",
                "object": {"id": self.note_id, "type": "Note", "content": "Hi"},
            },
        )

    def answer(self, **fields):
        obj = {
            "id": f"{BOB}/statuses/1",
            "type": "Note",
            "attributedTo": BOB,
            "inReplyTo": self.note_id,
            "content": "<p>hello</p>",
            "to": [PUBLIC],
            **fields,
        }
        author = {"id": BOB, "preferredUsername": "bob", "name": "Bob", "url": BOB}
        return ingest_reply(obj, author=author)

    def tv_entry(self, **fields):
        return upsert_remote_tv_review(
            self.peer,
            {
                "id": "https://peer.example/notes/tv/1",
                "type": "Note",
                "tv": {"type": "show", "tmdb_id": 1396},
                "watchState": "complete",
                "rating": 4.5,
                "url": "https://peer.example/notes/tv/1",
                "to": [PUBLIC],
                **fields,
            },
        )


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class PeerDatesTests(Peers):
    def test_an_answer_dated_where_no_database_could_keep_it_is_dated_on_arrival(self):
        for moment in UNKEEPABLE:
            with self.subTest(moment):
                FediReply.objects.all().delete()
                before = timezone.now()

                reply = self.answer(published=moment)

                self.assertGreaterEqual(reply.published, before)

    def test_an_edit_dated_where_no_database_could_keep_it_is_dated_on_arrival(self):
        self.answer(published="2026-08-10T12:00:00Z")
        before = timezone.now()

        reply = self.answer(published="2026-08-10T12:00:00Z", updated=PAST_ANY_DATABASE)

        self.assertGreaterEqual(reply.updated_remote, before)

    def test_a_refreshed_answer_keeps_no_edit_date_no_database_could_keep(self):
        reply = self.answer(published="2026-08-10T12:00:00Z")
        edited = {"content": "<p>edited</p>", "updated": PAST_ANY_DATABASE}

        with patch.object(refresher, "_http_get_ap", _fake_get(200, edited, {})):
            refresher.refresh_reply(reply.ap_id)

        reply.refresh_from_db()
        self.assertEqual(reply.content_html, "<p>edited</p>")
        self.assertIsNone(reply.updated_remote)

    def test_a_review_dated_where_no_database_could_keep_it_is_kept_undated(self):
        for moment in UNKEEPABLE:
            with self.subTest(moment):
                FediRemoteReview.objects.all().delete()

                record_remote_activity(ACTOR_ID, activity(note(published=moment)))

                self.assertIsNone(FediRemoteReview.objects.get().published)

    def test_a_tv_entry_dated_where_no_database_could_keep_it_is_kept_undated(self):
        for moment in UNKEEPABLE:
            with self.subTest(moment):
                FediRemoteTvReview.objects.all().delete()

                self.assertIsNone(self.tv_entry(published=moment).published)

    def test_an_impossible_day_watched_leaves_the_entry_without_one(self):
        record_remote_activity(ACTOR_ID, activity(note(startTime="2026-02-30")))
        film = FediRemoteReview.objects.get()
        series = self.tv_entry(startTime="2026-02-30T00:00:00Z")

        self.assertIsNone(film.watched_date)
        self.assertIsNone(series.watched_date)
        self.assertEqual(film.rating, 4.0)

    def test_an_impossible_day_in_an_older_note_s_words_falls_back_to_when_it_was_written(self):
        older = {"content": "Watched Gladiator on 2026-02-30.", "published": "2026-08-10T12:00:00Z"}

        self.assertEqual(note_moment(older).isoformat(), "2026-08-10T12:00:00+00:00")

    def test_a_date_with_no_offset_is_read_as_utc(self):
        record_remote_activity(ACTOR_ID, activity(note(published="2026-08-10T12:00:00")))

        entry = FediRemoteReview.objects.get()
        self.assertEqual(entry.published.isoformat(), "2026-08-10T12:00:00+00:00")


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class PagesUnderPeerDatesOnPostgresqlTests(Peers):
    """PostgreSQL only: it is the database that would store what it cannot give back."""

    def setUp(self):
        if connection.vendor != "postgresql":
            self.skipTest("PostgreSQL only")
        super().setUp()

    def test_the_post_an_answer_past_year_9999_answers_still_draws(self):
        self.answer(published=PAST_ANY_DATABASE)

        response = self.client.get(
            reverse("note_object", args=[self.note_uuid]), HTTP_ACCEPT="text/html"
        )

        self.assertEqual(response.status_code, 200)

    def test_a_film_with_a_review_dated_past_year_9999_still_draws(self):
        record_remote_activity(ACTOR_ID, activity(note(published=PAST_ANY_DATABASE, to=[PUBLIC])))

        response = self.client.get(reverse("movie_details", args=[self.movie.id]))

        self.assertEqual(response.status_code, 200)

    def test_a_series_with_an_entry_dated_past_year_9999_still_draws(self):
        self.tv_entry(published=PAST_ANY_DATABASE)

        response = self.client.get(reverse("tv_show", args=[self.show.id]))

        self.assertEqual(response.status_code, 200)
