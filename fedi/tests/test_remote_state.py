"""What this server remembers about a remote object outlives the request that read it.

``FediRemoteState`` is the single row saying when a peer's note was last asked
about, which validators it answered with, and whether asking again is worth the
call. Three things have to hold for that row to be trustworthy: it is keyed on
the IRI as normalised rather than as the peer spelled it, the objects stored
before the table existed were backfilled into it, and every status a peer can
answer with moves it exactly one way — a fresh copy, an unchanged one, or a
deletion this server has to mirror.

The last of those is the one that matters most: a reply whose author took it
back answers ``404`` or ``410``, and that is not a failure to be retried with
backoff. It is the peer's final answer, so the row counts a success and the
reply stops being shown here.
"""

import importlib
from datetime import timedelta
from unittest.mock import Mock, patch

from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase
from django.utils import timezone

from fedi import remote_state
from fedi.models import FediFollower, FediFollowing, FediRemoteState, FediReply
from fedi.services import refresher
from fedi.utils import normalize_ap_id
from fedi.utils_remote import PEER_MARKUP_MAX_CHARS

REMOTE_ACTOR = "https://remote.example/users/a"


class DummyResp:
    def __init__(self, headers=None):
        self.headers = headers or {}


def _fake_get(status, data=None, headers=None):
    def inner(url, etag=None, last_modified=None, timeout=10.0, signer=None):
        return status, data, DummyResp(headers or {})

    return inner


class RemoteStateIdentityTests(TestCase):
    def setUp(self):
        cache.clear()

    def test_get_or_create_normalizes(self):
        state = remote_state.get_or_create("https://EXAMPLE.com/foo/", FediRemoteState.NOTE)

        self.assertEqual(state.ap_id, "https://example.com/foo")
        self.assertEqual(state.host, "example.com")


class RemoteStateBackfillTests(TestCase):
    """Migration 0011 has to find the remote things already stored."""

    @classmethod
    def setUpTestData(cls):
        user = get_user_model().objects.create_user(username="bob", password="pwd")
        cls.reply = FediReply.objects.create(
            parent_note_id="https://example.com/notes/1",
            ap_id="https://remote.example/notes/1",
            author_actor_id=REMOTE_ACTOR,
            published=timezone.now(),
        )
        FediFollower.objects.create(
            actor=user.fediactor,
            remote_actor_id=REMOTE_ACTOR,
            inbox="https://remote.example/inbox",
        )

    def test_backfill_creates_states(self):
        migration = importlib.import_module("fedi.migrations.0011_backfill_remote_state")

        # Called against the live registry rather than a historical one, so the
        # claim is about the backfill itself and not about walking the migration
        # graph — which would cost a TransactionTestCase.
        migration.backfill(apps, None)

        self.assertTrue(
            FediRemoteState.objects.filter(
                ap_id=normalize_ap_id(self.reply.ap_id), kind="reply"
            ).exists()
        )
        self.assertTrue(
            FediRemoteState.objects.filter(
                ap_id=normalize_ap_id(REMOTE_ACTOR), kind="actor"
            ).exists()
        )


class RefreshReplyTransitionTests(TestCase):
    """One walk, because each status is read against what the one before it left."""

    def setUp(self):
        cache.clear()

    def test_an_edit_read_bare_keeps_the_addressing_the_answer_arrived_with(self):
        reader = get_user_model().objects.create_user("reader", password="pwd")
        FediFollowing.objects.create(
            actor=reader.fediactor, remote_actor_id=REMOTE_ACTOR, state=FediFollowing.ACCEPTED
        )
        followers = f"{REMOTE_ACTOR}/followers"
        reply = FediReply.objects.create(
            parent_note_id="https://example.com/notes/1",
            ap_id="https://remote.example/notes/44",
            author_actor_id=REMOTE_ACTOR,
            published=timezone.now() - timedelta(days=1),
            raw={"id": "https://remote.example/notes/44", "type": "Note", "to": [followers]},
        )
        edited = {"id": reply.ap_id, "type": "Note", "content": "<p>edited</p>"}
        fetch = Mock(side_effect=_fake_get(200, edited, {}))

        with patch.object(refresher, "_http_get_ap", fetch):
            refresher.refresh_reply(reply.ap_id)

        fetch.assert_called_once()
        reply.refresh_from_db()
        self.assertEqual(reply.audience, "followers")

    def stored_past_what_is_drawn(self, said):
        return FediReply.objects.create(
            parent_note_id="https://example.com/notes/1",
            ap_id="https://remote.example/notes/42",
            author_actor_id=REMOTE_ACTOR,
            published=timezone.now() - timedelta(days=1),
            content_html=said,
            raw={"content": said},
        )

    def test_a_refresh_counts_no_edit_its_peer_did_not_make(self):
        said = "<p>" + "x" * (PEER_MARKUP_MAX_CHARS + 1) + "</p>"
        reply = self.stored_past_what_is_drawn(said)

        with patch.object(refresher, "_http_get_ap", _fake_get(200, {"content": said}, {})):
            result = refresher.refresh_reply(reply.ap_id)

        self.assertNotIn("updated", result)
        reply.refresh_from_db()
        self.assertEqual(reply.content_html, said)
        self.assertEqual(reply.edit_count, 0)

    def test_a_refresh_counts_an_edit_its_peer_made(self):
        said = "<p>" + "x" * (PEER_MARKUP_MAX_CHARS + 1) + "</p>"
        reply = self.stored_past_what_is_drawn(said)
        edited = {"content": "<p>edited</p>"}

        with patch.object(refresher, "_http_get_ap", _fake_get(200, edited, {})):
            result = refresher.refresh_reply(reply.ap_id)

        self.assertTrue(result["updated"])
        reply.refresh_from_db()
        self.assertEqual(reply.content_html, "<p>edited</p>")
        self.assertEqual(reply.edit_count, 1)

    def test_refresh_reply_transitions(self):
        reply = FediReply.objects.create(
            parent_note_id="https://example.com/notes/1",
            ap_id="https://remote.example/notes/42",
            author_actor_id=REMOTE_ACTOR,
            published=timezone.now() - timedelta(days=1),
        )

        data = {"content": "<p>hi</p>"}
        headers = {"ETag": 'W/"1"', "Last-Modified": "Mon, 01 Jan 2024 00:00:00 GMT"}
        with patch.object(refresher, "_http_get_ap", _fake_get(200, data, headers)):
            result = refresher.refresh_reply(reply.ap_id)

        self.assertTrue(result["ok"])
        self.assertTrue(result["updated"])
        state = FediRemoteState.objects.get(ap_id=normalize_ap_id(reply.ap_id), kind="reply")
        # Kept so the next call can offer them and be told nothing changed.
        self.assertEqual(state.etag, 'W/"1"')
        self.assertEqual(state.last_modified, "Mon, 01 Jan 2024 00:00:00 GMT")
        self.assertTrue(state.content_fingerprint)

        prev_checked = state.last_checked_at
        with patch.object(refresher, "_http_get_ap", _fake_get(304, None, {})):
            refresher.refresh_reply(reply.ap_id)

        state.refresh_from_db()
        self.assertGreater(state.last_checked_at, prev_checked)

        with patch.object(refresher, "_http_get_ap", _fake_get(404, None, {})):
            refresher.refresh_reply(reply.ap_id)

        state.refresh_from_db()
        # Gone is an answer, not an error: nothing is scheduled for a retry.
        self.assertEqual(state.error_count, 0)
        self.assertIsNotNone(FediReply.objects.get(pk=reply.pk).deleted_at)

        gone = FediReply.objects.create(
            parent_note_id="https://example.com/notes/2",
            ap_id="https://remote.example/notes/43",
            author_actor_id=REMOTE_ACTOR,
            published=timezone.now() - timedelta(days=1),
        )
        with patch.object(refresher, "_http_get_ap", _fake_get(410, None, {})):
            refresher.refresh_reply(gone.ap_id)

        self.assertIsNotNone(FediReply.objects.get(pk=gone.pk).deleted_at)
        gone_state = FediRemoteState.objects.get(ap_id=normalize_ap_id(gone.ap_id), kind="reply")
        self.assertEqual(gone_state.error_count, 0)
