"""A peer's entry about a film TMDB could not vouch for yet is filed once it can."""

import json
import traceback
from io import StringIO
from unittest.mock import patch

import requests
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.management import call_command
from django.test import RequestFactory, TestCase, override_settings

from connectors.tmdb_connector import TmdbUnavailable
from fedi.models import FediFollowing, FediRemoteActivity, FediRemoteActor, FediRemoteReview
from fedi.services.movies import upsert_remote_review
from fedi.services.remote_sync import file_held_entry
from fedi.shelves import peer_shelves
from fedi.tasks import MAX_RETRY, file_held_entry_task, process_inbox_activity
from fedi.tests.fakes import A_SIGNATURE
from fedi.views import inbox
from notifications.models import Notification

AP_CT = 'application/ld+json; profile="https://www.w3.org/ns/activitystreams"'
PUBLIC = "https://www.w3.org/ns/activitystreams#Public"
BOB = "https://remote.example/users/bob"
STALKER = {"id": 1398, "imdb_id": "tt0079944", "title": "Stalker", "overview": "The Zone."}
DOWN = requests.ConnectionError("down")


def down_once():
    """TMDB failing the first time it is asked, and answering every time after."""
    calls = []

    def answer(tmdb_id):
        calls.append(tmdb_id)
        if len(calls) == 1:
            raise DOWN
        return STALKER

    return answer


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class EntryFiledOnceTmdbAnswersTests(TestCase):
    def setUp(self):
        cache.clear()
        alice = get_user_model().objects.create_user("alice", password="pwd")
        profile = alice.userprofile
        profile.fedi_enabled = True
        profile.save()
        self.alice = alice.fediactor
        self.bob = FediRemoteActor.objects.create(
            id=BOB, username="bob", host="remote.example", is_moviebuff=True
        )
        FediFollowing.objects.create(
            actor=self.alice, remote_actor_id=BOB, state=FediFollowing.ACCEPTED
        )

    def note(self, n=1, **overrides):
        return {
            "id": f"https://remote.example/notes/{n}",
            "type": "Note",
            "attributedTo": BOB,
            "content": "Watched Stalker with @alice",
            "to": [PUBLIC],
            "cc": [self.alice.actor_id],
            "tag": [{"type": "Mention", "href": self.alice.actor_id}],
            "movie": {"tmdb_id": 1398},
            "rating": 4.0,
            **overrides,
        }

    def deliver(self, note, *, tmdb, kind="Create"):
        """Deliver ``note`` through the inbox while TMDB answers ``tmdb`` in turn."""
        activity = {
            "id": f"{note['id']}/{kind.lower()}",
            "type": kind,
            "actor": BOB,
            "object": note,
        }
        req = RequestFactory().post(
            "/users/alice/inbox",
            json.dumps(activity),
            content_type=AP_CT,
            HTTP_SIGNATURE=A_SIGNATURE,
        )
        with (
            patch("fedi.tasks.verify_http_signature", return_value=({"id": BOB}, f"{BOB}#key")),
            patch("fedi.views.process_inbox_activity.delay", side_effect=process_inbox_activity),
            patch("fedi.services.movies.TMDbConnector") as connector,
            self.captureOnCommitCallbacks(execute=True),
        ):
            connector.return_value.get_movie_details.side_effect = tmdb
            inbox(req, "alice")
        return connector.return_value.get_movie_details

    def test_an_entry_that_arrived_while_tmdb_was_down_is_filed_once_it_answers(self):
        self.deliver(self.note(), tmdb=down_once())

        entry = FediRemoteReview.objects.get()
        self.assertEqual((entry.movie.title, entry.rating), ("Stalker", 4.0))
        self.assertEqual(FediRemoteActivity.objects.get().movie, entry.movie)
        self.assertEqual(Notification.objects.count(), 1)

    def test_tmdb_down_for_good_leaves_the_post_and_gives_up(self):
        asked = self.deliver(self.note(), tmdb=DOWN)

        self.assertFalse(FediRemoteReview.objects.exists())
        self.assertTrue(FediRemoteActivity.objects.exists())
        self.assertEqual(asked.call_count, 1 + MAX_RETRY + 1)

    def test_the_last_version_stored_is_the_one_filed(self):
        with patch("fedi.tasks.queue_with_backoff"):
            self.deliver(self.note(), tmdb=DOWN)
            self.deliver(self.note(rating=2.0), tmdb=DOWN, kind="Update")

        with patch("fedi.services.movies.TMDbConnector") as connector:
            connector.return_value.get_movie_details.return_value = STALKER
            self.assertTrue(file_held_entry(BOB, "https://remote.example/notes/1"))

        self.assertEqual(FediRemoteReview.objects.get().rating, 2.0)

    def test_a_post_taken_down_meanwhile_files_nothing(self):
        self.assertFalse(file_held_entry(BOB, "https://remote.example/notes/1"))

    def outlasted_the_retries(self, **overrides):
        """Leave a note stored with its film still unknown, past every retry."""
        with patch("fedi.tasks.queue_with_backoff"):
            self.deliver(self.note(**overrides), tmdb=DOWN)
        self.assertIsNone(FediRemoteActivity.objects.get().movie)

    def backfill_with_tmdb_answering(self):
        with patch("fedi.services.movies.TMDbConnector") as connector:
            connector.return_value.get_movie_details.return_value = STALKER
            call_command("backfill_remote_reviews", fetch=True, stdout=StringIO())

    def test_past_the_retries_the_backfill_puts_the_entry_on_the_shelf(self):
        self.outlasted_the_retries()

        self.backfill_with_tmdb_answering()

        film = FediRemoteReview.objects.get().movie
        self.assertEqual(FediRemoteActivity.objects.get().movie, film)
        self.assertEqual([card["title"] for card in peer_shelves(self.bob)["watched"]], ["Stalker"])

    def test_the_backfill_files_an_entry_with_no_grade_and_no_words_too(self):
        self.outlasted_the_retries(rating=None, movieAction="watched")

        self.backfill_with_tmdb_answering()

        self.assertFalse(FediRemoteReview.objects.exists())
        self.assertEqual(FediRemoteActivity.objects.get().movie.title, "Stalker")

    def test_a_backfill_that_may_not_fetch_files_nothing_new(self):
        self.outlasted_the_retries()

        with patch("fedi.services.movies.TMDbConnector") as connector:
            call_command("backfill_remote_reviews", stdout=StringIO())

        connector.assert_not_called()
        self.assertIsNone(FediRemoteActivity.objects.get().movie)


def tmdb_failing_with_the_key_in_the_address(request, **_kwargs):
    """Answer a TMDB read with a 500, the way ``requests`` hands one back."""
    response = requests.Response()
    response.status_code = 500
    response.url = request.url
    response.request = request
    return response


def tmdb_unreachable_with_the_key_in_the_address(request, **_kwargs):
    """Refuse a TMDB read, chained the way ``requests`` chains what urllib3 raised."""
    try:
        raise OSError(f"Max retries exceeded with url: {request.path_url}")
    except OSError as cause:
        raise requests.ConnectionError(cause, request=request) from cause


@override_settings(TMDB_API_KEY="SEKRETKEY")
class TmdbKeyStaysOutOfTheLogTests(TestCase):
    """TMDB's key travels in the address, and a ``requests`` error quotes the address."""

    def setUp(self):
        cache.clear()
        self.bob = FediRemoteActor.objects.create(
            id=BOB, username="bob", host="remote.example", is_moviebuff=True
        )
        self.note = {
            "id": "https://remote.example/notes/1",
            "type": "Note",
            "attributedTo": BOB,
            "to": [PUBLIC],
            "movie": {"tmdb_id": 1398},
            "rating": 4.0,
        }

    def test_what_tmdb_failing_raises_holds_no_key_down_its_whole_chain(self):
        for failing in (
            tmdb_failing_with_the_key_in_the_address,
            tmdb_unreachable_with_the_key_in_the_address,
        ):
            with (
                self.subTest(failing=failing.__name__),
                patch("requests.adapters.HTTPAdapter.send", side_effect=failing),
                self.assertRaises(TmdbUnavailable) as raised,
            ):
                upsert_remote_review(self.bob, self.note)
            told = "".join(traceback.format_exception(raised.exception))
            self.assertNotIn("SEKRETKEY", told)
            self.assertNotIn("api_key", told)
            self.assertIsNone(raised.exception.__cause__)

    def test_a_held_entry_tried_again_logs_no_key(self):
        FediRemoteActivity.objects.create(
            remote_actor=self.bob,
            ap_id=f"{self.note['id']}/create",
            type="Create",
            payload={"id": f"{self.note['id']}/create", "type": "Create", "object": self.note},
        )
        with (
            patch(
                "requests.adapters.HTTPAdapter.send",
                side_effect=tmdb_failing_with_the_key_in_the_address,
            ),
            self.assertLogs("celery.app.trace", level="INFO") as retried,
            self.assertLogs("fedi", level="INFO") as noted,
        ):
            file_held_entry_task.apply(args=[BOB, self.note["id"]])
        logged = [*retried.output, *noted.output]
        self.assertTrue(any("retry" in line for line in logged))
        self.assertTrue(any("remote.entry.unfiled" in line for line in logged))
        self.assertNotIn("SEKRETKEY", "".join(logged))
        for record in [*retried.records, *noted.records]:
            self.assertNotIn("SEKRETKEY", str(vars(record)))
