"""Markup Django refuses to strip costs its author the words, and nobody the page."""

import json
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import Client, RequestFactory, SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from fedi.models import (
    FediActivity,
    FediFollowing,
    FediRemoteActivity,
    FediRemoteActor,
    FediRemoteList,
)
from fedi.services.pieces import content_warning, mark_in
from fedi.services.remote_sync import record_remote_activity
from fedi.services.replies import ingest_reply
from fedi.tasks import process_inbox_activity
from fedi.tests.fakes import A_SIGNATURE
from fedi.tests.peer_lists import BOB, LATER, list_post
from fedi.views import inbox
from users.models import UserProfile

PUBLIC = "https://www.w3.org/ns/activitystreams#Public"
AP_CT = 'application/ld+json; profile="https://www.w3.org/ns/activitystreams"'
OURS = "https://example.com/notes/11111111-2222-3333-4444-555555555555"
REFUSED = ("<" * 51 + "a>" * 51, "<a" + "<" * 60 + "x" * 1000)


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class PagesDrawingRefusedMarkupTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.alice = get_user_model().objects.create_user("alice", password="pwd")
        profile = self.alice.userprofile
        profile.fedi_enabled = True
        profile.save()
        self.signed_in = Client()
        self.signed_in.force_login(self.alice)
        self.bob = FediRemoteActor.objects.create(
            id=BOB, username="bob", host="remote.example", is_moviebuff=True
        )

    def assert_answer(self, *pages):
        for page in pages:
            for reader in (self.client, self.signed_in):
                with self.subTest(page=page, signed_in=reader is self.signed_in):
                    self.assertEqual(reader.get(page).status_code, 200)

    def follow_bob(self):
        FediFollowing.objects.get_or_create(
            actor=self.alice.fediactor,
            remote_actor_id=BOB,
            defaults={
                "state": FediFollowing.ACCEPTED,
                "follow_ap_id": "https://example.com/users/alice/follows/bob",
            },
        )

    def deliver(self, activity):
        request = RequestFactory().post(
            "/users/alice/inbox",
            json.dumps(activity),
            content_type=AP_CT,
            HTTP_SIGNATURE=A_SIGNATURE,
        )
        with (
            patch("fedi.tasks.verify_http_signature") as verify,
            patch("fedi.views.process_inbox_activity.delay") as queued,
            patch("fedi.tasks._queue"),
        ):
            verify.return_value = ({"id": BOB}, f"{BOB}#main-key")
            queued.side_effect = lambda rec_id: process_inbox_activity(rec_id)
            return inbox(request, "alice")

    def test_a_strangers_answer_leaves_the_post_it_answers_on_its_pages(self):
        actor = self.alice.fediactor
        FediActivity.objects.create(
            actor=actor,
            ap_id="https://example.com/activity/1",
            object_id=OURS,
            type="Create",
            visibility="public",
            payload={
                "id": "https://example.com/activity/1",
                "type": "Create",
                "actor": actor.actor_id,
                "to": [PUBLIC],
                "object": {
                    "id": OURS,
                    "type": "Note",
                    "attributedTo": actor.actor_id,
                    "to": [PUBLIC],
                    "content": "Watched a film.",
                },
            },
        )
        for index, summary in enumerate(REFUSED):
            ingest_reply(
                {
                    "id": f"https://remote.example/notes/{index}",
                    "type": "Note",
                    "attributedTo": BOB,
                    "inReplyTo": OURS,
                    "content": "<p>hi</p>",
                    "summary": summary,
                    "to": [PUBLIC],
                    "published": "2026-11-04T10:00:00Z",
                },
                author={"id": BOB, "preferredUsername": "bob", "url": BOB},
            )

        self.assert_answer(
            reverse("local_timeline"),
            reverse("actor", args=["alice"]),
            OURS,
        )

    def test_a_followed_peers_post_leaves_its_pages_answering(self):
        self.follow_bob()
        for index, summary in enumerate(REFUSED):
            note = {
                "id": f"https://remote.example/notes/{index}",
                "type": "Note",
                "attributedTo": BOB,
                "content": "<p>Watched a film.</p>",
                "summary": summary,
                "to": [PUBLIC],
                "published": "2026-11-04T10:00:00Z",
            }
            record_remote_activity(
                BOB, {"id": f"{note['id']}/create", "type": "Create", "actor": BOB, "object": note}
            )
        kept = FediRemoteActivity.objects.first()
        # About no title, so in the feed only for whoever asks for everything.
        UserProfile.objects.filter(user=self.alice).update(feed_shows_other_topics=True)

        self.assert_answer(
            reverse("remote_profile", args=["remote.example", "bob"]),
            reverse("remote_note", args=[kept.id]),
        )
        feed = self.signed_in.get(reverse("subscribed_timeline"))
        self.assertContains(feed, "Watched a film.")
        self.assertNotContains(feed, "could not be shown")

    def test_a_list_under_such_a_summary_is_kept_and_edited_as_any_other(self):
        self.follow_bob()
        for summary in REFUSED:
            with self.subTest(summary=summary[:8]):
                FediRemoteList.objects.all().delete()
                FediRemoteActivity.objects.all().delete()
                post = list_post(items=[])
                post["object"]["summary"] = summary
                self.deliver(post)
                self.assertEqual(FediRemoteList.objects.count(), 1)
                self.assertEqual(FediRemoteActivity.objects.count(), 1)

                edit = list_post(verb="Update", name="Renamed", updated=LATER, items=[])
                edit["object"]["summary"] = summary
                self.deliver(edit)

                self.assertEqual(FediRemoteList.objects.get().name, "Renamed")
                self.assertEqual(FediRemoteActivity.objects.count(), 1)
                self.assert_answer(reverse("remote_profile", args=["remote.example", "bob"]))


class ReadingRefusedMarkupTests(SimpleTestCase):
    def test_such_a_warning_is_no_warning(self):
        for summary in REFUSED:
            self.assertEqual(content_warning({"summary": summary}), "")

    def test_a_warning_keeps_its_words_and_loses_its_tags(self):
        self.assertEqual(content_warning({"summary": "<p>Ends  badly</p>"}), "Ends badly")

    def test_a_catalogue_peers_comment_in_such_markup_says_nothing(self):
        note = {"relatedWith": [{"type": "Comment", "content": REFUSED[0]}]}
        self.assertEqual(mark_in(note).review, "")
