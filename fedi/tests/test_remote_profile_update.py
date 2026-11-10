"""A peer whose profile moved, and a peer whose account is gone."""

import json
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import RequestFactory, TestCase, override_settings
from django.utils import timezone

from fedi.models import (
    FediFollower,
    FediFollowing,
    FediLike,
    FediRemoteActivity,
    FediRemoteActor,
    FediReply,
    FediShare,
)
from fedi.services.profiles import (
    absorb_actor_update,
    forget_remote_actor,
    icon_url,
    names_the_actor,
)
from fedi.tasks import process_inbox_activity
from fedi.tests.fakes import A_SIGNATURE
from fedi.utils import _actor_cache_key
from fedi.views import inbox

BOB = "https://remote.example/users/bob"
AP_CT = 'application/ld+json; profile="https://www.w3.org/ns/activitystreams"'


def bob_document(**changes) -> dict:
    document = {
        "id": BOB,
        "type": "Person",
        "preferredUsername": "bob",
        "name": "Bob",
        "summary": "<p>Watches westerns.</p>",
        "icon": {"type": "Image", "url": "https://remote.example/bob.png"},
        "inbox": f"{BOB}/inbox",
        "endpoints": {"sharedInbox": "https://remote.example/inbox"},
    }
    document.update(changes)
    return document


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class AbsorbActorUpdateTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user(username="alice", password="pwd")
        cls.known = FediRemoteActor.objects.create(
            id=BOB,
            username="bob",
            display_name="Bob",
            avatar_url="https://remote.example/old.png",
            summary="<p>Watches westerns.</p>",
            host="remote.example",
        )

    def follower(self):
        return FediFollower.objects.create(
            actor=self.user.fediactor,
            remote_actor_id=BOB,
            inbox=f"{BOB}/inbox",
            display_name="Bob",
            avatar_url="https://remote.example/old.png",
            state=FediFollower.ACCEPTED,
        )

    def test_only_an_actor_document_from_its_own_sender_counts(self):
        self.assertTrue(names_the_actor(bob_document(), BOB))
        # A note is a post, and belongs to the branch that reads posts.
        self.assertFalse(names_the_actor({"id": BOB, "type": "Note"}, BOB))
        # Somebody else's profile is not theirs to rewrite.
        self.assertFalse(names_the_actor(bob_document(), "https://remote.example/users/eve"))
        self.assertFalse(names_the_actor("just-an-id", BOB))

    def test_a_new_name_and_picture_are_taken_in(self):
        moved = absorb_actor_update(
            BOB, bob_document(name="Bobby", icon={"url": "https://remote.example/new.png"})
        )

        self.assertTrue(moved)
        self.known.refresh_from_db()
        self.assertEqual(self.known.display_name, "Bobby")
        self.assertEqual(self.known.avatar_url, "https://remote.example/new.png")

    def test_remote_markup_is_sanitized_on_the_way_in(self):
        absorb_actor_update(BOB, bob_document(summary="<script>alert(1)</script>hi"))

        self.known.refresh_from_db()
        self.assertNotIn("<script>", self.known.summary)
        self.assertIn("hi", self.known.summary)

    def test_a_bio_a_peer_cleared_is_cleared_here(self):
        absorb_actor_update(BOB, bob_document(summary=""))

        self.known.refresh_from_db()
        self.assertEqual(self.known.summary, "")

    def test_the_follower_row_follows_the_profile(self):
        follower = self.follower()

        absorb_actor_update(
            BOB, bob_document(name="Bobby", icon={"url": "https://remote.example/new.png"})
        )

        follower.refresh_from_db()
        self.assertEqual(follower.display_name, "Bobby")
        self.assertEqual(follower.avatar_url, "https://remote.example/new.png")

    def test_an_inbox_the_document_omits_is_left_where_it_was(self):
        follower = self.follower()
        document = bob_document()
        document.pop("inbox")
        document.pop("endpoints")

        absorb_actor_update(BOB, document)

        follower.refresh_from_db()
        # A peer that sent no inbox has not closed it; clearing it would strand
        # every delivery to them.
        self.assertEqual(follower.inbox, f"{BOB}/inbox")

    def test_a_stranger_is_not_written_down_on_the_strength_of_an_update(self):
        eve = "https://remote.example/users/eve"

        absorb_actor_update(eve, bob_document(id=eve, preferredUsername="eve"))

        self.assertFalse(FediRemoteActor.objects.filter(id=eve).exists())

    def test_the_cached_document_is_dropped_so_the_next_read_is_fresh(self):
        cache.set(_actor_cache_key(BOB), bob_document(), 300)

        absorb_actor_update(BOB, bob_document(name="Bobby"))

        self.assertIsNone(cache.get(_actor_cache_key(BOB)))

    def test_a_picture_sent_as_a_list_or_a_bare_address_is_still_found(self):
        self.assertEqual(
            icon_url({"icon": "https://remote.example/bare.png"}),
            "https://remote.example/bare.png",
        )
        self.assertEqual(
            icon_url({"icon": [{"url": "https://remote.example/first.png"}]}),
            "https://remote.example/first.png",
        )
        self.assertEqual(icon_url({}), "")


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class ForgetRemoteActorTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user(username="alice", password="pwd")
        cls.actor = cls.user.fediactor
        cls.remote = FediRemoteActor.objects.create(
            id=BOB, username="bob", display_name="Bob", host="remote.example"
        )

    def test_everything_held_for_a_deleted_account_goes(self):
        FediRemoteActivity.objects.create(
            remote_actor=self.remote,
            ap_id=f"{BOB}/activities/1",
            type="Create",
            payload={"object": {"type": "Note", "id": f"{BOB}/notes/1"}},
        )
        FediFollower.objects.create(actor=self.actor, remote_actor_id=BOB, inbox=f"{BOB}/inbox")
        FediFollowing.objects.create(actor=self.actor, remote_actor_id=BOB)
        FediLike.objects.create(
            parent_note_id="https://example.com/notes/1", ap_id=f"{BOB}/likes/1", actor_id=BOB
        )
        FediShare.objects.create(
            parent_note_id="https://example.com/notes/1",
            ap_id=f"{BOB}/shares/1",
            actor_id=BOB,
        )

        self.assertTrue(forget_remote_actor(BOB))

        self.assertFalse(FediRemoteActor.objects.filter(id=BOB).exists())
        # The entries filed under the actor go with the cascade.
        self.assertFalse(FediRemoteActivity.objects.exists())
        self.assertFalse(FediFollower.objects.exists())
        self.assertFalse(FediFollowing.objects.exists())
        self.assertFalse(FediLike.objects.exists())
        self.assertFalse(FediShare.objects.exists())

    def test_their_replies_are_tombstoned_rather_than_dropped(self):
        reply = FediReply.objects.create(
            parent_note_id="https://example.com/notes/1",
            ap_id=f"{BOB}/notes/reply",
            author_actor_id=BOB,
            content_html="<p>Good one.</p>",
            published=timezone.now(),
        )

        forget_remote_actor(BOB)

        reply.refresh_from_db()
        # A row rather than nothing, so the same Delete arriving twice is
        # answered without going looking for what is no longer there.
        self.assertIsNotNone(reply.deleted_at)

    def test_nothing_named_is_nothing_deleted(self):
        self.assertFalse(forget_remote_actor(""))
        self.assertTrue(FediRemoteActor.objects.filter(id=BOB).exists())


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class InboxRoutesProfileChangesTests(TestCase):
    """The whole way in: delivered, signature-checked, and acted on."""

    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user(username="alice", password="pwd")
        profile = cls.user.userprofile
        profile.fedi_enabled = True
        profile.save()
        cls.actor = cls.user.fediactor
        cls.remote = FediRemoteActor.objects.create(
            id=BOB, username="bob", display_name="Bob", host="remote.example"
        )
        FediFollowing.objects.create(
            actor=cls.actor, remote_actor_id=BOB, state=FediFollowing.ACCEPTED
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
        ):
            verify.return_value = ({"id": BOB}, f"{BOB}#main-key")
            queued.side_effect = lambda rec_id: process_inbox_activity(rec_id)
            return inbox(request, "alice")

    def test_an_update_carrying_a_person_moves_the_profile(self):
        response = self.deliver(
            {
                "id": f"{BOB}/activities/9",
                "type": "Update",
                "actor": BOB,
                "object": bob_document(name="Bobby"),
            }
        )

        self.assertEqual(response.status_code, 202)
        self.remote.refresh_from_db()
        self.assertEqual(self.remote.display_name, "Bobby")
        # A profile is not a post: it must not land among the things they wrote.
        self.assertFalse(FediRemoteActivity.objects.exists())

    def test_a_delete_naming_the_actor_forgets_the_account(self):
        response = self.deliver(
            {"id": f"{BOB}/activities/10", "type": "Delete", "actor": BOB, "object": BOB}
        )

        self.assertEqual(response.status_code, 202)
        self.assertFalse(FediRemoteActor.objects.filter(id=BOB).exists())
        self.assertFalse(FediFollowing.objects.exists())

    def test_a_delete_naming_a_post_still_only_forgets_that_post(self):
        FediRemoteActivity.objects.create(
            remote_actor=self.remote,
            ap_id=f"{BOB}/activities/1",
            type="Create",
            payload={"object": {"type": "Note", "id": f"{BOB}/notes/1"}},
        )

        self.deliver(
            {
                "id": f"{BOB}/activities/11",
                "type": "Delete",
                "actor": BOB,
                "object": f"{BOB}/notes/1",
            }
        )

        self.assertFalse(FediRemoteActivity.objects.exists())
        self.assertTrue(FediRemoteActor.objects.filter(id=BOB).exists())
