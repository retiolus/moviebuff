"""A post kept to a few is read by GET only by an account it is for, signing as itself."""

import re
import uuid
from datetime import timedelta
from email.utils import format_datetime
from io import StringIO
from unittest.mock import patch
from urllib.parse import urlparse

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.http import Http404
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from fedi.keys import remember_key
from fedi.models import (
    FediActivity,
    FediBlock,
    FediBlocking,
    FediFollower,
    FediFollowing,
    FediRemoteKey,
)
from fedi.services.domains import SUSPEND, block_domain
from fedi.services.profiles import absorb_actor_update, forget_the_person_behind
from fedi.serving import ReaderRefused, reader_for, reader_given
from fedi.tests.fakes import APeer
from fedi.utils import absolute_url, key_signed
from movies.models import Movie
from movies.tests.factories import logged

BOB = APeer("https://peer.example/users/bob")
CAROL = APeer("https://other.example/users/carol")

SHARED = "public, max-age=60, stale-while-revalidate=60"


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class ReadingByASignedGetTests(TestCase):
    """Alice posts for her followers; Bob follows her from afar; Carol does not."""

    @classmethod
    def setUpTestData(cls):
        cls.alice = get_user_model().objects.create_user(username="alice", password="pwd")
        profile = cls.alice.userprofile
        profile.fedi_enabled = True
        profile.save()
        cls.follower = FediFollower.objects.create(
            actor=cls.alice.fediactor,
            remote_actor_id=BOB.actor_id,
            inbox=f"{BOB.actor_id}/inbox",
            state=FediFollower.ACCEPTED,
        )
        for peer in (BOB, CAROL):
            remember_key(peer.key_id, peer.actor_id, peer.public_key_pem)

    def setUp(self):
        delivery = patch("fedi.tasks.deliver_activity.delay")
        delivery.start()
        self.addCleanup(delivery.stop)
        self.kept = self.viewing("followers")

    def viewing(self, visibility, tmdb_id=1):
        entry = logged(
            user=self.alice,
            movie=Movie.objects.create(tmdb_id=tmdb_id, title=f"Film {tmdb_id}"),
            watched_date=timezone.now(),
            visibility=visibility,
        )
        entry.refresh_from_db()
        return entry

    def get(self, path, peer=None, **signing):
        unsigned = {"HTTP_ACCEPT": "application/activity+json"}
        signed = peer.signs(path, **signing) if peer else unsigned
        return self.client.get(path, **signed)

    def outbox(self, peer=None, **signing):
        page = self.get("/users/alice/outbox?page=1", peer, **signing)
        self.assertEqual(page.status_code, 200)
        return [item["object"]["id"] for item in page.json()["orderedItems"]]

    def note_path(self, entry):
        return urlparse(entry.ap_object_id).path

    def test_an_accepted_follower_signing_reads_what_is_for_followers(self):
        self.assertIn(self.kept.ap_object_id, self.outbox(BOB))

    def test_nobody_else_does(self):
        self.assertNotIn(self.kept.ap_object_id, self.outbox(CAROL))
        self.assertNotIn(self.kept.ap_object_id, self.outbox())

    def test_nor_a_follower_turned_away(self):
        self.follower.state = FediFollower.BLOCKED
        self.follower.save()

        self.assertNotIn(self.kept.ap_object_id, self.outbox(BOB))

    def test_a_key_not_held_reads_as_nobody(self):
        FediRemoteKey.objects.all().delete()

        self.assertNotIn(self.kept.ap_object_id, self.outbox(BOB))

    def test_a_signature_that_leaves_the_host_out_reads_as_nobody(self):
        self.assertNotIn(self.kept.ap_object_id, self.outbox(BOB, covered="(request-target) date"))

    def test_so_does_one_made_for_another_server(self):
        self.assertNotIn(self.kept.ap_object_id, self.outbox(BOB, host="elsewhere.example"))

    def test_and_one_made_long_ago(self):
        stale = format_datetime(timezone.now() - timedelta(minutes=70), usegmt=True)

        self.assertNotIn(self.kept.ap_object_id, self.outbox(BOB, date=stale))

    def test_a_garbled_signature_is_a_plain_get_and_not_an_error(self):
        self.assertNotIn(self.kept.ap_object_id, self.outbox(BOB, signature="not*base64"))

    def test_so_is_a_date_no_clock_can_hold(self):
        for absurd in (
            "Tue, 01 Jan 10000000000000000000 00:00:00 GMT",
            "Fri, 31 Dec 9999 23:58:00 GMT",
        ):
            with self.subTest(absurd):
                self.assertNotIn(self.kept.ap_object_id, self.outbox(BOB, date=absurd))

    def test_the_request_line_counts_with_its_query_or_without(self):
        page = self.client.get("/users/alice/outbox?page=1", **BOB.signs("/users/alice/outbox"))

        ids = [item["object"]["id"] for item in page.json()["orderedItems"]]
        self.assertIn(self.kept.ap_object_id, ids)

    def test_there_is_no_page_before_the_first(self):
        self.assertEqual(self.get("/users/alice/outbox?page=0").status_code, 404)
        self.assertEqual(self.get("/users/alice/followers?page=-1").status_code, 404)

    def test_there_is_no_page_past_what_a_database_counts(self):
        for asked in (str(2**63 - 1), "9" * 30):
            with self.subTest(page=asked):
                self.assertEqual(self.get(f"/users/alice/outbox?page={asked}").status_code, 404)

    def test_a_follower_reads_the_note_and_no_cache_may_keep_it(self):
        note = self.get(self.note_path(self.kept), BOB)

        self.assertEqual(note.status_code, 200)
        self.assertEqual(note["Cache-Control"], "private, no-store")
        self.assertIn("Signature", note["Vary"])

    def test_an_open_post_may_be_kept_a_minute_by_any_cache_whoever_reads_it(self):
        entry = self.viewing("public", tmdb_id=2)

        for path in (self.note_path(entry), urlparse(entry.activity.ap_id).path):
            for peer in (None, BOB, CAROL):
                with self.subTest(path=path, peer=peer and peer.actor_id):
                    answer = self.get(path, peer)
                    self.assertEqual(answer.status_code, 200)
                    self.assertEqual(answer["Cache-Control"], SHARED)

    def test_the_page_at_an_open_post_s_address_is_never_shared(self):
        page = self.client.get(self.note_path(self.viewing("public", tmdb_id=2)))

        self.assertEqual(page.status_code, 200)
        self.assertNotIn("public", page.get("Cache-Control", ""))

    def test_a_signature_never_opens_the_page_a_person_reads(self):
        signed = {**BOB.signs(self.note_path(self.kept)), "HTTP_ACCEPT": "text/html"}

        page = self.client.get(self.note_path(self.kept), **signed)

        self.assertEqual(page.status_code, 404)

    def test_anybody_else_is_answered_as_though_it_did_not_exist(self):
        unknown = self.get(f"/notes/{uuid.uuid4()}", CAROL)

        refused = self.get(self.note_path(self.kept), CAROL)

        self.assertEqual(refused.status_code, 404)
        token = re.compile(rb'(value|nonce)="[^"]*"')
        self.assertEqual(token.sub(b"", refused.content), token.sub(b"", unknown.content))

    def test_a_note_s_collections_open_as_far_as_the_note(self):
        likes = f"{self.note_path(self.kept)}/likes"

        self.assertEqual(self.get(likes, BOB).status_code, 200)
        self.assertEqual(self.get(likes, CAROL).status_code, 404)

    def test_an_entry_kept_to_its_author_opens_to_nobody(self):
        only_me = self.viewing("direct", tmdb_id=2)

        self.assertEqual(self.get(self.note_path(only_me), BOB).status_code, 404)

    def test_what_names_an_account_opens_to_it_and_to_nobody_else(self):
        note_id = absolute_url(reverse("note_object", args=[uuid.uuid4()]))
        FediActivity.objects.create(
            actor=self.alice.fediactor,
            ap_id=absolute_url(f"/activities/{uuid.uuid4()}"),
            type="Create",
            visibility="direct",
            payload={"type": "Create", "object": {"id": note_id, "to": [CAROL.actor_id]}},
        )
        path = urlparse(note_id).path

        self.assertEqual(self.get(path, CAROL).status_code, 200)
        self.assertEqual(self.get(path, BOB).status_code, 404)
        self.assertNotIn(note_id, self.outbox(CAROL))

    def test_a_post_taken_down_says_so_to_its_readers_alone(self):
        activity = self.kept.activity
        activity.deleted_at = timezone.now()
        activity.save()
        path = urlparse(activity.ap_id).path

        gone, refused = self.get(path, BOB), self.get(path, CAROL)

        self.assertEqual(gone.status_code, 410)
        self.assertEqual(refused.status_code, 404)
        for answer in (gone, refused):
            self.assertNotIn("public", answer.get("Cache-Control", ""))

    @override_settings(FEDI_SIGNED_GET_RATELIMIT=1)
    def test_signed_reads_are_held_to_a_budget(self):
        self.get(self.note_path(self.kept), BOB)

        refused = self.get(self.note_path(self.kept), BOB)

        self.assertEqual(refused.status_code, 429)
        self.assertEqual(refused["Retry-After"], "60")

    @override_settings(FEDI_SIGNED_GET_RATELIMIT=0)
    def test_but_a_public_post_is_never_refused_for_its_signature(self):
        public = self.viewing("public", tmdb_id=3)

        self.assertEqual(self.get(self.note_path(public), BOB).status_code, 200)


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class ReadingAsAnAccountKeptOutTests(TestCase):
    """Alice blocks Carol, or Carol's server is suspended: Carol's server reads nothing of hers."""

    @classmethod
    def setUpTestData(cls):
        cls.alice = get_user_model().objects.create_user(username="alice", password="pwd")
        profile = cls.alice.userprofile
        profile.fedi_enabled = True
        profile.save()
        remember_key(CAROL.key_id, CAROL.actor_id, CAROL.public_key_pem)

    def setUp(self):
        delivery = patch("fedi.tasks.deliver_activity.delay")
        delivery.start()
        self.addCleanup(delivery.stop)
        entry = logged(
            user=self.alice,
            movie=Movie.objects.create(tmdb_id=1, title="Film"),
            watched_date=timezone.now(),
            visibility="public",
        )
        entry.refresh_from_db()
        self.note = urlparse(entry.ap_object_id).path

    def get(self, path, peer=None):
        headers = peer.signs(path) if peer else {"HTTP_ACCEPT": "application/activity+json"}
        return self.client.get(path, **headers)

    def outbox(self, peer=None):
        return self.get("/users/alice/outbox?page=1", peer).json()["orderedItems"]

    def test_an_account_she_blocked_reads_not_even_her_public_posts(self):
        FediBlocking.objects.create(actor=self.alice.fediactor, remote_actor_id=CAROL.actor_id)

        self.assertEqual(self.get(self.note, CAROL).status_code, 404)
        self.assertEqual(self.outbox(CAROL), [])

    def test_nor_one_that_blocked_her(self):
        FediBlock.objects.create(actor=self.alice.fediactor, remote_actor_id=CAROL.actor_id)

        self.assertEqual(self.get(self.note, CAROL).status_code, 404)

    def test_nor_an_account_on_a_server_the_moderators_suspended(self):
        block_domain(domain="other.example", severity=SUSPEND)

        self.assertEqual(self.get(self.note, CAROL).status_code, 404)
        self.assertEqual(self.outbox(CAROL), [])

    def test_a_read_nobody_signed_still_reads_what_is_open(self):
        FediBlocking.objects.create(actor=self.alice.fediactor, remote_actor_id=CAROL.actor_id)

        self.assertEqual(self.get(self.note).status_code, 200)
        self.assertEqual(len(self.outbox()), 1)

    def test_a_block_on_somebody_else_does_not_reach_this_reader(self):
        FediBlocking.objects.create(actor=self.alice.fediactor, remote_actor_id=BOB.actor_id)

        self.assertEqual(self.get(self.note, CAROL).status_code, 200)

    def test_a_post_addressed_to_her_is_closed_to_her_once_blocked(self):
        # The block cuts follows but not a post's addressing, so the post would
        # otherwise still open to the account it named.
        note_id = absolute_url(reverse("note_object", args=[uuid.uuid4()]))
        activity = FediActivity.objects.create(
            actor=self.alice.fediactor,
            ap_id=absolute_url(f"/activities/{uuid.uuid4()}"),
            type="Create",
            visibility="direct",
            payload={"type": "Create", "object": {"id": note_id, "to": [CAROL.actor_id]}},
        )
        path = urlparse(activity.ap_id).path
        self.assertEqual(self.get(path, CAROL).status_code, 200)

        FediBlocking.objects.create(actor=self.alice.fediactor, remote_actor_id=CAROL.actor_id)

        self.assertEqual(self.get(path, CAROL).status_code, 404)

    def test_a_refusal_is_kept_from_every_cache(self):
        FediBlocking.objects.create(actor=self.alice.fediactor, remote_actor_id=CAROL.actor_id)

        for path in (
            self.note,
            "/users/alice/outbox",
            "/users/alice/outbox?page=1",
            "/users/alice/shelf/complete",
            "/users/alice/followers",
            "/users/alice/followers?page=1",
            "/users/alice/following",
            "/users/alice/following?page=1",
        ):
            answer = self.get(path, CAROL)
            self.assertEqual(answer["Cache-Control"], "private, no-store", path)
            self.assertIn("Signature", answer["Vary"], path)

    def test_naming_a_blocked_account_s_key_without_its_signature_reads_as_nobody(self):
        FediBlocking.objects.create(actor=self.alice.fediactor, remote_actor_id=CAROL.actor_id)
        forged = {
            "HTTP_ACCEPT": "application/activity+json",
            "HTTP_SIGNATURE": (
                f'keyId="{CAROL.key_id}",headers="(request-target) host date",signature="AAAA"'
            ),
        }
        for path in (
            self.note,
            "/users/alice/outbox?page=1",
            "/users/alice/shelf/complete",
            "/users/alice/followers",
            "/users/alice/following",
        ):
            claimed, unsigned = self.client.get(path, **forged), self.get(path)
            self.assertEqual(claimed.status_code, 200, path)
            self.assertEqual(claimed.content, unsigned.content, path)
            self.assertEqual(claimed.get("Cache-Control"), unsigned.get("Cache-Control"), path)
            self.assertEqual(claimed["Vary"], unsigned["Vary"], path)

    def test_her_shelves_and_follow_lists_come_back_empty(self):
        FediFollower.objects.create(
            actor=self.alice.fediactor,
            remote_actor_id=BOB.actor_id,
            inbox=f"{BOB.actor_id}/inbox",
            state=FediFollower.ACCEPTED,
        )
        FediFollowing.objects.create(
            actor=self.alice.fediactor,
            remote_actor_id=BOB.actor_id,
            state=FediFollowing.ACCEPTED,
        )
        FediBlocking.objects.create(actor=self.alice.fediactor, remote_actor_id=CAROL.actor_id)

        self.assertEqual(self.get("/users/alice/shelf/complete", CAROL).json()["totalItems"], 0)
        self.assertEqual(self.get("/users/alice/following", CAROL).json()["totalItems"], 0)
        self.assertEqual(
            self.get("/users/alice/following?page=1", CAROL).json()["orderedItems"], []
        )
        self.assertEqual(self.get("/users/alice/following").json()["totalItems"], 1)
        self.assertEqual(
            self.get("/users/alice/followers?page=1", CAROL).json()["orderedItems"], []
        )
        self.assertEqual(self.get("/users/alice/followers", CAROL).json()["totalItems"], 0)
        self.assertEqual(
            self.get("/users/alice/followers?page=1").json()["orderedItems"], [BOB.actor_id]
        )
        self.assertEqual(len(self.get("/users/alice/shelf/complete").json()["orderedItems"]), 1)

    def test_a_key_named_with_a_host_no_url_can_hold_is_a_plain_get(self):
        for key_id in ("https://[x#main-key", "https://[zz]/u#k"):
            headers = {
                "HTTP_ACCEPT": "application/activity+json",
                "HTTP_SIGNATURE": (
                    f'keyId="{key_id}",headers="(request-target) host date",signature="AAAA"'
                ),
            }
            for path in (self.note, f"{self.note}/likes", "/users/alice/outbox?page=1"):
                self.assertEqual(self.client.get(path, **headers).status_code, 200)

    @override_settings(FEDI_SIGNED_GET_RATELIMIT=0)
    def test_refusing_an_open_post_spends_no_budget(self):
        FediBlocking.objects.create(actor=self.alice.fediactor, remote_actor_id=CAROL.actor_id)

        self.assertEqual(self.get(self.note, CAROL).status_code, 404)


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class WhoAThingIsReadForTests(TestCase):
    """The rule every signed read asks, given only an author and a degree."""

    @classmethod
    def setUpTestData(cls):
        cls.actor = get_user_model().objects.create_user(username="alice").fediactor
        FediFollower.objects.create(
            actor=cls.actor,
            remote_actor_id=BOB.actor_id,
            inbox=f"{BOB.actor_id}/inbox",
            state=FediFollower.ACCEPTED,
        )
        for peer in (BOB, CAROL):
            remember_key(peer.key_id, peer.actor_id, peer.public_key_pem)

    def read(self, visibility, peer=None, named=()):
        path = "/lists/1"
        headers = peer.signs(path) if peer else {"HTTP_ACCEPT": "application/activity+json"}
        request = RequestFactory().get(path, **headers)
        return reader_for(request, actor=self.actor, visibility=visibility, named=named)

    def test_reader_for_reads_a_post_by_its_visibility(self):
        for visibility in ("public", "unlisted"):
            self.assertIsNone(self.read(visibility))
            self.assertIsNone(self.read(visibility, BOB))
        self.assertEqual(self.read("followers", BOB), BOB.actor_id)
        self.assertEqual(self.read("direct", CAROL, named=[CAROL.actor_id]), CAROL.actor_id)
        for visibility, peer, named in (
            ("followers", None, ()),
            ("followers", CAROL, ()),
            ("direct", BOB, [CAROL.actor_id]),
            ("direct", None, [CAROL.actor_id]),
        ):
            with self.subTest(visibility=visibility, peer=peer), self.assertRaises(Http404):
                self.read(visibility, peer, named)

    def test_reader_given_refuses_a_signer_kept_apart_from_an_open_list(self):
        FediBlocking.objects.create(actor=self.actor, remote_actor_id=CAROL.actor_id)

        for visibility in ("public", "unlisted"):
            with self.subTest(visibility=visibility):
                with self.assertRaises(ReaderRefused):
                    reader_given(CAROL.actor_id, actor=self.actor, visibility=visibility)
                self.assertIsNone(reader_given(None, actor=self.actor, visibility=visibility))
                self.assertIsNone(
                    reader_given(BOB.actor_id, actor=self.actor, visibility=visibility)
                )


class LearningTheKeysTests(TestCase):
    """A key is learned from its owner, out of band, and let go with them."""

    def test_a_profile_update_brings_its_new_key(self):
        remember_key(BOB.key_id, BOB.actor_id, "an old key")

        absorb_actor_update(BOB.actor_id, BOB.document())

        self.assertEqual(FediRemoteKey.objects.get().public_key_pem, BOB.public_key_pem)

    def test_a_key_under_a_new_name_replaces_the_old_one(self):
        remember_key(f"{BOB.actor_id}#old", BOB.actor_id, "an old key")

        remember_key(BOB.key_id, BOB.actor_id, BOB.public_key_pem)

        self.assertEqual(list(FediRemoteKey.objects.values_list("key_id", flat=True)), [BOB.key_id])

    def test_a_key_too_long_to_hold_is_not_held(self):
        remember_key(BOB.key_id, BOB.actor_id, BOB.public_key_pem)

        self.assertFalse(
            remember_key(f"{BOB.actor_id}#{'k' * 600}", BOB.actor_id, BOB.public_key_pem)
        )
        self.assertEqual(FediRemoteKey.objects.get().key_id, BOB.key_id)

    def test_an_account_gone_takes_its_key_with_it(self):
        remember_key(BOB.key_id, BOB.actor_id, BOB.public_key_pem)

        forget_the_person_behind(BOB.actor_id)

        self.assertFalse(FediRemoteKey.objects.exists())

    def test_nobody_takes_over_a_key_filed_under_somebody_else(self):
        remember_key(BOB.key_id, BOB.actor_id, BOB.public_key_pem)
        eve = "https://peer.example/users/eve"
        squatting = {
            "id": eve,
            "publicKey": {"id": BOB.key_id, "owner": eve, "publicKeyPem": "eve's key"},
        }

        absorb_actor_update(eve, squatting)

        key = FediRemoteKey.objects.get()
        self.assertEqual((key.owner, key.public_key_pem), (BOB.actor_id, BOB.public_key_pem))

    def test_a_key_filed_below_its_owner_is_held(self):
        remember_key(f"{BOB.actor_id}/main-key", BOB.actor_id, BOB.public_key_pem)

        self.assertEqual(FediRemoteKey.objects.get().owner, BOB.actor_id)

    def test_a_document_cannot_vouch_for_somebody_else_s_key(self):
        stolen = {**BOB.document(), "id": CAROL.actor_id}

        absorb_actor_update(BOB.actor_id, stolen)

        self.assertFalse(FediRemoteKey.objects.exists())

    def test_the_keys_of_followers_from_before_are_learned_by_a_command(self):
        alice = get_user_model().objects.create_user(username="alice", password="pwd")
        FediFollower.objects.create(
            actor=alice.fediactor,
            remote_actor_id=BOB.actor_id,
            inbox=f"{BOB.actor_id}/inbox",
            state=FediFollower.ACCEPTED,
        )

        with patch(
            "fedi.management.commands.remember_follower_keys.fetch_actor",
            return_value=BOB.document(),
        ):
            call_command("remember_follower_keys", stdout=StringIO())

        self.assertEqual(FediRemoteKey.objects.get().owner, BOB.actor_id)


class KeysOfAnotherKindTests(SimpleTestCase):
    def test_a_key_that_is_not_rsa_signed_nothing(self):
        pem = (
            ec.generate_private_key(ec.SECP256R1())
            .public_key()
            .public_bytes(
                serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
            )
            .decode()
        )

        self.assertFalse(key_signed(pem, b"signature", ["date: today"]))
