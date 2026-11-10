"""What a peer answers to a delivery costs a bounded read, and never the delivery."""

import gzip
import time
import tracemalloc
from unittest.mock import Mock, patch

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase, override_settings

from fedi import tasks
from fedi.models import FediActivity, FediDelivery, FediFollower
from fedi.tests.fakes import A_PUBLIC_ADDRESS, AnsweringPeer, HeaderDrip, answer
from fedi.utils import (
    DELIVERY_SECONDS,
    DELIVERY_TIMEOUT_S,
    REFUSAL_MAX_BYTES,
    post_activity,
    post_as_it_was_signed,
)

INFLATED = 32 * 1024 * 1024
SQUEEZED = gzip.compress(b"x" * INFLATED)
PEAK_ALLOWED = 2 * 1024 * 1024


def chunked(status: bytes, body: bytes, *headers: bytes) -> bytes:
    pieces = [body[at : at + 16384] for at in range(0, len(body), 16384)]
    framed = b"".join(b"%x\r\n" % len(piece) + piece + b"\r\n" for piece in pieces)
    return b"\r\n".join(
        [
            b"HTTP/1.1 " + status,
            b"Transfer-Encoding: chunked",
            b"Connection: close",
            *headers,
            b"",
            framed + b"0\r\n\r\n",
        ]
    )


@override_settings(ACTIVITYPUB_DOMAIN="https://example.com")
class DeliveryAnswerBoundsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.actor = get_user_model().objects.create_user("alice", password="x").fediactor

    def setUp(self):
        judged = patch("fedi.utils.checked_addresses", return_value=["127.0.0.1"])
        judged.start()
        self.addCleanup(judged.stop)

    def post_to(self, peer):
        return post_activity(self.actor, peer.url("/inbox"), {"type": "Create"})

    def peak_of(self, sent, send=None):
        send = send or self.post_to
        with AnsweringPeer(sent) as peer:
            tracemalloc.start()
            try:
                found = send(peer)
                _now, peak = tracemalloc.get_traced_memory()
            finally:
                tracemalloc.stop()
        return found, peak

    def test_a_small_compressed_answer_is_never_inflated(self):
        gzipped = b"Content-Encoding: gzip"
        for label, sent, status in (
            ("taken", answer(b"200 OK", SQUEEZED, gzipped), 200),
            ("taken, chunked", chunked(b"200 OK", SQUEEZED, gzipped), 200),
            ("refused", answer(b"500 Oops", SQUEEZED, gzipped), 500),
            ("refused, chunked", chunked(b"500 Oops", SQUEEZED, gzipped), 500),
        ):
            with self.subTest(label):
                found, peak = self.peak_of(sent)

                self.assertEqual(found.status_code, status)
                self.assertLess(peak, PEAK_ALLOWED)

    def test_the_door_for_what_was_signed_earlier_reads_no_more(self):
        sent = answer(b"500 Oops", SQUEEZED, b"Content-Encoding: gzip")

        found, peak = self.peak_of(
            sent, lambda peer: post_as_it_was_signed(peer.url("/i"), b"{}", {})
        )

        self.assertEqual(found.status_code, 500)
        self.assertLess(peak, PEAK_ALLOWED)

    def test_an_answer_dripping_its_headers_is_cut_at_its_deadline(self):
        with (
            HeaderDrip(seconds=5) as peer,
            patch("fedi.utils.DELIVERY_SECONDS", 0.5),
        ):
            started = time.monotonic()
            found = self.post_to(peer)

        self.assertIsNone(found)
        self.assertLess(time.monotonic() - started, 3)

    def test_a_delivery_taken_is_taken_however_broken_what_follows(self):
        for label, sent in (
            ("not the gzip it says", answer(b"202 OK", b"not gzip", b"Content-Encoding: gzip")),
            ("short of its length", b"HTTP/1.1 202 OK\r\nContent-Length: 500\r\n\r\nshort"),
        ):
            with self.subTest(label), AnsweringPeer(sent) as peer:
                self.assertEqual(self.post_to(peer).status_code, 202)

    def test_a_refusal_keeps_its_status_however_broken_what_follows(self):
        sent = answer(b"500 Oops", b"not gzip", b"Content-Encoding: gzip")
        with AnsweringPeer(sent) as peer:
            found = self.post_to(peer)

        self.assertEqual((found.status_code, found.text), (500, ""))

    def test_a_refusal_says_its_reason_in_a_bounded_piece_a_column_can_hold(self):
        with AnsweringPeer(answer(b"403 No", b"blocked\x00 " + b"y" * 100_000)) as peer:
            found = self.post_to(peer)

        self.assertEqual(found.status_code, 403)
        self.assertTrue(found.text.startswith("blocked y"))
        self.assertLessEqual(len(found.text), REFUSAL_MAX_BYTES)

    def test_what_a_delivery_asks_of_the_dial(self):
        with (
            patch("fedi.utils.checked_addresses", return_value=[A_PUBLIC_ADDRESS]),
            patch("fedi.utils.dialling.request") as dialled,
        ):
            dialled.return_value = Mock(status_code=202)
            post_activity(self.actor, "https://peer.example/inbox", {"type": "Create"})

        self.assertTrue(dialled.call_args.kwargs["stream"])
        self.assertEqual(dialled.call_args.kwargs["timeout"], DELIVERY_TIMEOUT_S)
        self.assertEqual(dialled.call_args.kwargs["within"], DELIVERY_SECONDS)
        dialled.return_value.close.assert_called_once()


@override_settings(ACTIVITYPUB_DOMAIN="https://example.com")
class DeliveryBooksTests(TestCase):
    """What a follower's server answers reaches the row the way it always did."""

    @classmethod
    def setUpTestData(cls):
        cls.actor = get_user_model().objects.create_user("alice", password="x").fediactor

    def setUp(self):
        judged = patch("fedi.utils.checked_addresses", return_value=["127.0.0.1"])
        judged.start()
        self.addCleanup(judged.stop)
        self.activity = FediActivity.objects.create(
            actor=self.actor,
            ap_id="https://example.com/activities/1",
            type="Accept",
            payload={"id": "https://example.com/activities/1", "type": "Accept"},
            visibility="public",
        )

    def delivered_to(self, peer):
        follower = FediFollower.objects.create(
            actor=self.actor,
            remote_actor_id="https://drip.test/users/mallory",
            inbox=peer.url("/inbox"),
            state=FediFollower.ACCEPTED,
        )
        with patch.object(tasks.deliver_activity, "retry", side_effect=RuntimeError("again")):
            try:
                tasks.deliver_activity(self.activity.id, follower.id)
            except RuntimeError:
                pass
        return FediDelivery.objects.get(activity=self.activity, follower=follower)

    def test_a_taken_delivery_with_a_broken_answer_is_sent(self):
        sent = answer(b"202 Accepted", b"not gzip", b"Content-Encoding: gzip")
        with AnsweringPeer(sent) as peer:
            row = self.delivered_to(peer)

        self.assertEqual((row.status, row.last_http_status), (FediDelivery.SENT, 202))

    def test_a_refused_delivery_stores_a_bounded_reason(self):
        with AnsweringPeer(answer(b"403 No", b"no\x00pe " + b"y" * 100_000)) as peer:
            row = self.delivered_to(peer)

        self.assertEqual(row.last_http_status, 403)
        self.assertTrue(row.last_error.startswith("nope y"))
        self.assertLessEqual(len(row.last_error), 500)


class SendsAreBoundedTests(SimpleTestCase):
    def test_every_task_that_posts_has_a_limit_it_is_not_requeued_past(self):
        for task in (
            tasks.deliver_activity,
            tasks.send_follow,
            tasks.send_undo_follow,
            tasks.send_to_actor,
            tasks.deliver_farewell,
        ):
            with self.subTest(task=task.name):
                self.assertGreater(task.time_limit, 2 * DELIVERY_SECONDS)
                # Celery acknowledges a task past its limit on this flag, whatever
                # ``reject_on_worker_lost`` does for a worker killed from outside.
                self.assertTrue(task.acks_on_failure_or_timeout)
