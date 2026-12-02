"""A delivery is read only once its signature binds the request, its body and its date."""

import json
from datetime import timedelta
from email.utils import format_datetime
from unittest.mock import patch

from celery.exceptions import Retry
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import RequestFactory, TestCase, override_settings
from django.utils import timezone

from fedi.keys import remember_key
from fedi.models import (
    FediFollower,
    FediInboxActivity,
    FediRemoteActor,
    FediRemoteKey,
    FediServer,
)
from fedi.services.spam import drop_held
from fedi.tasks import MAX_RETRY, process_inbox_activity, relearn_key
from fedi.tests.fakes import APeer
from fedi.utils import HttpSignatureError
from fedi.views import inbox, shared_inbox

BOB = APeer("https://peer.example/users/bob")
PATH = "/users/alice/inbox"
NOTE = f"{BOB.actor_id}/statuses/1"
DOWN = HttpSignatureError("down", status=503, temporary=True)


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class DeliverySignatureTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.alice = get_user_model().objects.create_user(username="alice", password="pwd")
        cls.body = json.dumps(
            {
                "id": f"{BOB.actor_id}/likes/1",
                "type": "Like",
                "actor": BOB.actor_id,
                "object": "https://example.com/notes/nothing",
            }
        ).encode()

    def deliver(self, headers, *, documents=None, received_at=None, body=None, record=None):
        """Store a delivery as the inbox does, then read it as the worker does."""
        record = record or FediInboxActivity.objects.create(
            actor=self.alice.fediactor,
            body=(body or self.body).decode(),
            headers=headers,
            method="POST",
            path=PATH,
        )
        if received_at is not None:
            FediInboxActivity.objects.filter(pk=record.pk).update(created_at=received_at)
        served = documents or {BOB.actor_id: BOB.document()}

        def fetch(address):
            if isinstance(served[address], Exception):
                raise served[address]
            return served[address]

        with (
            patch("fedi.utils.fetch_actor", side_effect=fetch),
            patch.object(process_inbox_activity, "retry", side_effect=Retry()) as retry,
        ):
            try:
                process_inbox_activity(record.id)
            except Retry:
                pass
        self.retried = retry.call_args.kwargs if retry.called else None
        record.refresh_from_db()
        return record

    def heard_from_before(self):
        FediServer.objects.create(host="peer.example", last_seen_at=timezone.now())

    def a_note(self, kind):
        return json.dumps(
            {
                "id": f"{NOTE}/{kind.lower()}",
                "type": kind,
                "actor": BOB.actor_id,
                "object": {"id": NOTE, "type": "Note", "content": "Hi"}
                if kind != "Delete"
                else {"id": NOTE, "type": "Tombstone"},
            }
        ).encode()

    def verified(self):
        """Whether the signature held: a key is learned from a delivery that verified."""
        return FediRemoteKey.objects.filter(owner=BOB.actor_id).exists()

    def test_a_delivery_signed_the_way_mastodon_signs_is_read(self):
        self.deliver(
            BOB.delivers(
                PATH,
                self.body,
                covered="(request-target) host date digest content-type",
                **{"content-type": "application/activity+json"},
            )
        )

        self.assertTrue(self.verified())

    def test_one_that_leaves_its_digest_out_is_not(self):
        record = self.deliver(BOB.delivers(PATH, self.body, covered="(request-target) host date"))

        self.assertIn("leaves", record.last_error)
        self.assertFalse(self.verified())

    def test_nor_one_that_leaves_its_date_out(self):
        self.deliver(BOB.delivers(PATH, self.body, covered="(request-target) host digest"))

        self.assertFalse(self.verified())

    def test_nor_one_made_for_another_server(self):
        record = self.deliver(BOB.delivers(PATH, self.body, host="elsewhere.example"))

        self.assertEqual(record.last_error, "Bad signature")

    def test_a_garbled_signature_fails_the_delivery_and_nothing_else(self):
        record = self.deliver(BOB.delivers(PATH, self.body, signature="not*base64"))

        self.assertEqual(record.status, FediInboxActivity.FAILED)
        self.assertEqual(record.last_error, "Invalid signature encoding")

    def test_a_delivery_that_waited_in_our_queue_was_not_late_when_it_came(self):
        sent = timezone.now() - timedelta(minutes=20)

        self.deliver(
            BOB.delivers(PATH, self.body, date=format_datetime(sent, usegmt=True)),
            received_at=sent,
        )

        self.assertTrue(self.verified())

    def test_what_a_signature_may_say_follows_mastodon(self):
        now = timezone.now()

        def date(**delta):
            return format_datetime(now + timedelta(**delta), usegmt=True)

        def epoch(**delta):
            return str(int((now + timedelta(**delta)).timestamp()))

        good = BOB.delivers(PATH, self.body)["Digest"].removeprefix("SHA-256=")
        hs2019 = {"algorithm": "hs2019", "covered": "(request-target) (created) digest"}
        for case, signed, read in (
            ("dated within the hour", {"date": date(minutes=-50)}, True),
            ("dated past it", {"date": date(minutes=-70)}, False),
            ("dated ahead within the hour", {"date": date(minutes=50)}, True),
            ("dated ahead past it", {"date": date(minutes=70)}, False),
            ("its digest one of a list", {"digest": f"SHA-512=AAAA, sha-256={good}"}, True),
            ("a list without SHA-256", {"digest": "SHA-512=AAAA"}, False),
            ("without the request line", {"covered": "host date digest"}, True),
            ("by hs2019 at its creation", {**hs2019, "created": epoch()}, True),
            ("created too long ago", {**hs2019, "created": epoch(minutes=-70)}, False),
            (
                "lasting as long as it says",
                {
                    "algorithm": "hs2019",
                    "covered": "(request-target) (created) (expires) digest",
                    "created": epoch(hours=-3),
                    "expires": epoch(hours=1),
                },
                True,
            ),
            (
                "rsa-sha256 claiming a creation",
                {**hs2019, "algorithm": "rsa-sha256", "created": epoch()},
                False,
            ),
            ("another algorithm", {"algorithm": "rsa-sha512"}, False),
            (
                "its creation said but not signed",
                {"algorithm": "hs2019", "date": date(minutes=-70), "created": epoch()},
                False,
            ),
            (
                "lasting past half a day",
                {
                    "algorithm": "hs2019",
                    "covered": "(request-target) (created) (expires) digest",
                    "created": epoch(hours=-14),
                    "expires": epoch(hours=1),
                },
                False,
            ),
            ("dated at the end of time", {"date": "Fri, 31 Dec 9999 23:58:00 GMT"}, False),
        ):
            with self.subTest(case):
                FediRemoteKey.objects.all().delete()
                self.deliver(BOB.delivers(PATH, self.body, **signed))
                self.assertEqual(self.verified(), read)

    def test_a_key_published_apart_from_its_actor_is_read_where_it_lives(self):
        key_id = f"{BOB.actor_id}/main-key"
        stub = {"id": BOB.actor_id, "publicKey": {**BOB.document()["publicKey"], "id": key_id}}

        self.deliver(
            BOB.delivers(PATH, self.body, key_id=key_id),
            documents={key_id: stub, BOB.actor_id: BOB.document()},
        )

        self.assertTrue(self.verified())

    def test_but_not_when_the_actor_it_names_publishes_another(self):
        key_id = f"{BOB.actor_id}/main-key"
        stub = {"id": BOB.actor_id, "publicKey": {**BOB.document()["publicKey"], "id": key_id}}
        elsewhere = {**BOB.document(), "publicKey": {"id": BOB.key_id, "publicKeyPem": "another"}}

        record = self.deliver(
            BOB.delivers(PATH, self.body, key_id=key_id),
            documents={key_id: stub, BOB.actor_id: elsewhere},
        )

        self.assertIn("does not publish", record.last_error)

    def test_nor_when_it_does_not_answer_to_the_id_it_was_asked_by(self):
        key_id = f"{BOB.actor_id}/main-key"
        stub = {"id": BOB.actor_id, "publicKey": BOB.document()["publicKey"]}

        record = self.deliver(
            BOB.delivers(PATH, self.body, key_id=key_id),
            documents={key_id: stub, BOB.actor_id: BOB.document()},
        )

        self.assertIn("answers for", record.last_error)

    def test_nor_a_key_that_says_it_belongs_to_somebody_else(self):
        claimed = {
            **BOB.document(),
            "publicKey": {**BOB.document()["publicKey"], "owner": "https://peer.example/users/eve"},
        }

        record = self.deliver(BOB.delivers(PATH, self.body), documents={BOB.actor_id: claimed})

        self.assertIn("is said to belong to", record.last_error)

    @override_settings(ACTIVITYPUB_DOMAIN="https://example.com:8443")
    def test_our_host_counts_with_its_port_or_without(self):
        for host in ("example.com:8443", "example.com"):
            with self.subTest(host=host):
                FediRemoteKey.objects.all().delete()

                self.deliver(BOB.delivers(PATH, self.body, host=host))

                self.assertTrue(self.verified())

    def test_an_account_gone_from_its_server_can_still_say_goodbye(self):
        remember_key(BOB.key_id, BOB.actor_id, BOB.public_key_pem)
        farewell = json.dumps(
            {
                "id": f"{BOB.actor_id}#delete",
                "type": "Delete",
                "actor": BOB.actor_id,
                "object": BOB.actor_id,
            }
        ).encode()

        record = self.deliver(
            BOB.delivers(PATH, farewell),
            documents={BOB.actor_id: HttpSignatureError("gone", status=410)},
            body=farewell,
        )

        self.assertEqual(record.status, FediInboxActivity.PROCESSED)
        self.assertFalse(FediRemoteKey.objects.exists())

    def test_a_public_goodbye_to_the_shared_inbox_ends_their_follow_of_a_member(self):
        remember_key(BOB.key_id, BOB.actor_id, BOB.public_key_pem)
        FediFollower.objects.create(
            actor=self.alice.fediactor,
            remote_actor_id=f"{BOB.actor_id}/",
            state=FediFollower.ACCEPTED,
        )
        held = FediInboxActivity.objects.create(
            actor=self.alice.fediactor,
            body="{}",
            status=FediInboxActivity.HELD,
            held_reasons=["links"],
            held_sender=BOB.actor_id,
            held_note_id=NOTE,
        )
        farewell = json.dumps(
            {
                "id": f"{BOB.actor_id}#delete",
                "type": "Delete",
                "actor": BOB.actor_id,
                "to": ["https://www.w3.org/ns/activitystreams#Public"],
                "object": BOB.actor_id,
            }
        ).encode()
        headers = BOB.delivers("/inbox", farewell)
        request = RequestFactory().post(
            "/inbox", farewell, content_type=headers.pop("Content-Type"), headers=headers
        )

        with (
            patch("fedi.utils.fetch_actor", side_effect=HttpSignatureError("gone", status=410)),
            patch("fedi.views.process_inbox_activity.delay", side_effect=process_inbox_activity),
        ):
            shared_inbox(request)

        self.assertEqual(
            FediInboxActivity.objects.exclude(pk=held.pk).get().status, FediInboxActivity.PROCESSED
        )
        self.assertFalse(FediFollower.objects.exists())
        self.assertFalse(FediInboxActivity.objects.filter(pk=held.pk).exists())

    def test_a_server_that_does_not_answer_now_is_checked_against_the_key_held(self):
        remember_key(BOB.key_id, BOB.actor_id, BOB.public_key_pem)
        FediRemoteActor.objects.create(id=BOB.actor_id, username="bob", display_name="Bob")

        with patch("fedi.tasks.record_reaction", return_value=False) as reacted:
            record = self.deliver(BOB.delivers(PATH, self.body), documents={BOB.actor_id: DOWN})

        self.assertEqual(record.status, FediInboxActivity.PROCESSED)
        self.assertEqual(reacted.call_args.kwargs["reactor"]["name"], "Bob")

    def test_a_key_held_that_no_longer_signs_is_asked_about_again_later(self):
        self.heard_from_before()
        remember_key(BOB.key_id, BOB.actor_id, self.alice.fediactor.public_key_pem)

        record = self.deliver(BOB.delivers(PATH, self.body), documents={BOB.actor_id: DOWN})

        self.assertEqual(record.status, FediInboxActivity.RECEIVED)
        self.assertIsNotNone(self.retried)

    def test_without_a_key_held_a_known_server_is_asked_again_later_body_kept(self):
        self.heard_from_before()

        record = self.deliver(BOB.delivers(PATH, self.body), documents={BOB.actor_id: DOWN})

        self.assertEqual(record.status, FediInboxActivity.RECEIVED)
        self.assertEqual((record.retry_count, record.body), (1, self.body.decode()))
        self.assertGreater(self.retried["countdown"], 0)

    def test_and_read_once_it_answers(self):
        self.heard_from_before()
        body = self.a_note("Create")
        record = self.deliver(BOB.delivers(PATH, body), body=body, documents={BOB.actor_id: DOWN})

        record = self.deliver(BOB.delivers(PATH, body), record=record)

        self.assertEqual(record.status, FediInboxActivity.PROCESSED)
        self.assertEqual((record.held_sender, record.held_note_id), ("", ""))

    def test_one_address_failing_is_checked_against_the_key_held_but_not_waited_for(self):
        self.heard_from_before()
        for status in (401, 408, 500):
            said = HttpSignatureError("one path", status=status, temporary=True)
            with self.subTest(status=status):
                FediRemoteKey.objects.all().delete()
                record = self.deliver(BOB.delivers(PATH, self.body), documents={BOB.actor_id: said})
                self.assertEqual((record.status, self.retried), (FediInboxActivity.FAILED, None))

                remember_key(BOB.key_id, BOB.actor_id, BOB.public_key_pem)
                record = self.deliver(BOB.delivers(PATH, self.body), documents={BOB.actor_id: said})
                self.assertEqual(record.status, FediInboxActivity.PROCESSED)

    def test_a_server_not_heard_from_lately_is_not_waited_for(self):
        FediServer.objects.create(
            host="peer.example", last_seen_at=timezone.now() - timedelta(days=60)
        )

        record = self.deliver(BOB.delivers(PATH, self.body), documents={BOB.actor_id: DOWN})

        self.assertEqual(record.status, FediInboxActivity.FAILED)
        self.assertIsNone(self.retried)

    def test_a_server_never_heard_from_is_not_waited_for(self):
        record = self.deliver(BOB.delivers(PATH, self.body), documents={BOB.actor_id: DOWN})

        self.assertEqual((record.status, record.body), (FediInboxActivity.FAILED, ""))
        self.assertIsNone(self.retried)

    def test_nor_for_more_than_its_tries(self):
        self.heard_from_before()
        record = FediInboxActivity.objects.create(
            actor=self.alice.fediactor,
            body=self.body.decode(),
            headers=BOB.delivers(PATH, self.body),
            path=PATH,
            retry_count=MAX_RETRY - 1,
        )

        record = self.deliver(record.headers, record=record, documents={BOB.actor_id: DOWN})

        self.assertEqual((record.status, record.body), (FediInboxActivity.FAILED, ""))

    def a_follow(self):
        return json.dumps(
            {
                "id": f"{BOB.actor_id}#follows/1",
                "type": "Follow",
                "actor": BOB.actor_id,
                "object": self.alice.fediactor.actor_id,
            }
        ).encode()

    def test_a_follow_whose_follower_cannot_be_read_now_waits_rather_than_go_unanswered(self):
        self.heard_from_before()
        remember_key(BOB.key_id, BOB.actor_id, BOB.public_key_pem)
        body = self.a_follow()

        with patch("fedi.tasks.fetch_actor", side_effect=DOWN):
            record = self.deliver(
                BOB.delivers(PATH, body), body=body, documents={BOB.actor_id: DOWN}
            )
            again = self.deliver(
                BOB.delivers(PATH, body), record=record, documents={BOB.actor_id: DOWN}
            )

        self.assertEqual((again.status, again.retry_count), (FediInboxActivity.RECEIVED, 2))
        self.assertFalse(FediFollower.objects.exists())

    def test_a_follow_taken_back_while_it_waits_never_makes_a_follower(self):
        self.heard_from_before()
        remember_key(BOB.key_id, BOB.actor_id, BOB.public_key_pem)
        body = self.a_follow()
        with patch("fedi.tasks.fetch_actor", side_effect=DOWN):
            waiting = self.deliver(
                BOB.delivers(PATH, body), body=body, documents={BOB.actor_id: DOWN}
            )
        undo = json.dumps(
            {
                "id": f"{BOB.actor_id}#follows/1/undo",
                "type": "Undo",
                "actor": BOB.actor_id,
                "object": json.loads(body),
            }
        ).encode()

        self.deliver(BOB.delivers(PATH, undo), body=undo)

        self.assertFalse(FediInboxActivity.objects.filter(pk=waiting.pk).exists())
        self.assertFalse(FediFollower.objects.exists())

    def test_but_not_for_more_than_its_tries(self):
        self.heard_from_before()
        remember_key(BOB.key_id, BOB.actor_id, BOB.public_key_pem)
        body = self.a_follow()
        record = FediInboxActivity.objects.create(
            actor=self.alice.fediactor,
            body=body.decode(),
            headers=BOB.delivers(PATH, body),
            path=PATH,
            retry_count=MAX_RETRY - 1,
        )

        with patch("fedi.tasks.fetch_actor", side_effect=DOWN):
            record = self.deliver(record.headers, record=record, documents={BOB.actor_id: DOWN})

        self.assertIsNone(self.retried)
        self.assertEqual(record.status, FediInboxActivity.FAILED)
        self.assertFalse(FediFollower.objects.exists())

    def test_a_follower_read_for_its_signature_is_answered_though_its_server_then_fails(self):
        body = self.a_follow()

        with (
            patch("fedi.tasks.fetch_actor", side_effect=DOWN),
            patch("fedi.tasks.answer_follow") as answered,
        ):
            record = self.deliver(BOB.delivers(PATH, body), body=body)

        self.assertEqual(record.status, FediInboxActivity.PROCESSED)
        self.assertEqual(FediFollower.objects.get().inbox, f"{BOB.actor_id}/inbox")
        answered.assert_called_once()

    def test_a_key_on_another_port_of_a_known_server_is_not_waited_for(self):
        self.heard_from_before()
        key_id = "https://peer.example:8443/users/bob#main-key"

        record = self.deliver(
            BOB.delivers(PATH, self.body, key_id=key_id),
            documents={"https://peer.example:8443/users/bob": DOWN},
        )

        self.assertEqual(record.status, FediInboxActivity.FAILED)

    def test_a_body_its_digest_does_not_match_is_not_waited_for(self):
        self.heard_from_before()
        headers = BOB.delivers(PATH, self.body)

        record = self.deliver(headers, body=b"{}", documents={BOB.actor_id: DOWN})

        self.assertEqual(
            (record.status, record.last_error), (FediInboxActivity.FAILED, "Bad digest")
        )

    def test_a_delete_naming_no_note_drops_no_delivery_waiting(self):
        waiting = FediInboxActivity.objects.create(
            actor=self.alice.fediactor,
            body="{}",
            retry_count=1,
            held_sender=BOB.actor_id,
            held_note_id="",
        )

        drop_held(BOB.actor_id, "")

        self.assertTrue(FediInboxActivity.objects.filter(pk=waiting.pk).exists())

    def test_an_answer_that_says_no_is_not_waited_for(self):
        self.heard_from_before()
        for said in (
            HttpSignatureError("gone", status=410),
            HttpSignatureError("Refusing to fetch actor"),
            HttpSignatureError("Not an actor", status=200),
        ):
            with self.subTest(said=str(said)):
                record = self.deliver(BOB.delivers(PATH, self.body), documents={BOB.actor_id: said})

                self.assertEqual(record.status, FediInboxActivity.FAILED)

    def test_a_note_deleted_while_its_delivery_waits_is_never_taken(self):
        self.heard_from_before()
        body = self.a_note("Create")
        waiting = self.deliver(BOB.delivers(PATH, body), body=body, documents={BOB.actor_id: DOWN})
        deleted = self.a_note("Delete")

        self.deliver(BOB.delivers(PATH, deleted), body=deleted)

        self.assertFalse(FediInboxActivity.objects.filter(pk=waiting.pk).exists())

    def test_a_delivery_a_delete_drops_while_it_is_taken_in_ends_quietly(self):
        body = self.a_note("Create")
        record = FediInboxActivity.objects.create(
            actor=self.alice.fediactor,
            body=body.decode(),
            headers=BOB.delivers(PATH, body),
            method="POST",
            path=PATH,
        )

        def dropped(*args, **kwargs):
            FediInboxActivity.objects.filter(pk=record.pk).delete()
            return {}

        with (
            patch("fedi.utils.fetch_actor", return_value=BOB.document()),
            patch("fedi.tasks.take_post", side_effect=dropped),
            patch.object(process_inbox_activity, "retry", side_effect=Retry()) as retry,
        ):
            self.assertTrue(process_inbox_activity(record.id))

        retry.assert_not_called()

    def test_a_follow_dropped_while_it_is_taken_in_ends_quietly(self):
        body = json.dumps(
            {
                "id": f"{BOB.actor_id}/follows/1",
                "type": "Follow",
                "actor": BOB.actor_id,
                "object": self.alice.fediactor.actor_id,
            }
        ).encode()
        record = FediInboxActivity.objects.create(
            actor=self.alice.fediactor,
            body=body.decode(),
            headers=BOB.delivers(PATH, body),
            method="POST",
            path=PATH,
        )

        def dropped(*args, **kwargs):
            FediInboxActivity.objects.filter(pk=record.pk).delete()
            return BOB.document()

        with (
            patch("fedi.utils.fetch_actor", return_value=BOB.document()),
            patch("fedi.tasks.fetch_actor", side_effect=dropped),
            patch("fedi.tasks.answer_follow"),
            patch("fedi.tasks.start_reading"),
            patch.object(process_inbox_activity, "retry", side_effect=Retry()) as retry,
        ):
            self.assertTrue(process_inbox_activity(record.id))

        retry.assert_not_called()
        self.assertTrue(FediFollower.objects.filter(remote_actor_id=BOB.actor_id).exists())

    def test_a_document_of_the_wrong_shape_fails_the_delivery_and_nothing_else(self):
        key = BOB.document()["publicKey"]
        for shape, said in (
            ({**BOB.document(), "id": ["not", "an", "address"]}, "No public key"),
            ({**BOB.document(), "publicKey": {**key, "owner": ["somebody"]}}, "said to belong"),
            ({**BOB.document(), "publicKey": {**key, "publicKeyPem": {"pem": 1}}}, "No public key"),
        ):
            with self.subTest(shape=shape):
                cache.clear()
                record = self.deliver(
                    BOB.delivers(PATH, self.body), documents={BOB.actor_id: shape}
                )

                self.assertEqual(record.status, FediInboxActivity.FAILED)
                self.assertIn(said, record.last_error)

    def test_a_key_that_names_its_owner_by_document_is_read(self):
        key = {**BOB.document()["publicKey"], "owner": {"id": BOB.actor_id}}

        self.deliver(
            BOB.delivers(PATH, self.body),
            documents={BOB.actor_id: {**BOB.document(), "publicKey": key}},
        )

        self.assertTrue(self.verified())

    def test_a_delivery_from_a_key_held_is_checked_before_anything_is_kept(self):
        another_key = self.alice.fediactor.public_key_pem
        too_old = "Mon, 01 Jan 2024 00:00:00 GMT"
        for case, held, headers, status, relearned in (
            ("signed by it", BOB.public_key_pem, {}, 202, False),
            ("signed by another", another_key, {}, 401, True),
            ("its digest wrong", BOB.public_key_pem, {"digest": "SHA-256=AAAA"}, 401, False),
            ("too old", BOB.public_key_pem, {"date": too_old}, 401, False),
            ("from a key not held", None, {"signature": "c2ln"}, 202, False),
        ):
            with self.subTest(case), patch("fedi.views.relearn_key_soon") as relearn:
                FediRemoteKey.objects.all().delete()
                if held:
                    remember_key(BOB.key_id, BOB.actor_id, held)
                FediInboxActivity.objects.all().delete()
                headers = BOB.delivers(PATH, self.body, **headers)
                request = RequestFactory().post(
                    PATH, self.body, content_type="application/activity+json", headers=headers
                )
                with patch("fedi.views.process_inbox_activity.delay"):
                    self.assertEqual(inbox(request, "alice").status_code, status)
                self.assertEqual(FediInboxActivity.objects.exists(), status == 202)
                self.assertEqual(relearn.called, relearned)

    def test_a_key_held_that_no_longer_signs_is_read_anew(self):
        remember_key(BOB.key_id, BOB.actor_id, self.alice.fediactor.public_key_pem)

        with patch("fedi.utils.fetch_actor", return_value=BOB.document()):
            relearn_key(BOB.key_id)

        self.assertEqual(FediRemoteKey.objects.get().public_key_pem, BOB.public_key_pem)

    def test_a_signature_this_server_cannot_read_is_turned_away_at_the_door(self):
        request = RequestFactory().post(
            PATH,
            self.body,
            content_type="application/activity+json",
            headers={"Signature-Input": 'wp=("@method");keyid="x"', "Signature": "wp=:AAAA:"},
        )

        response = inbox(request, "alice")

        self.assertEqual(response.status_code, 401)
        self.assertFalse(FediInboxActivity.objects.exists())
