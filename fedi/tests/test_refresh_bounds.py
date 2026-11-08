"""A peer's answer read again by the refresher is bounded like any other read of it."""

import gzip
import json
import time
import tracemalloc
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone

from fedi import remote_state
from fedi.models import FediFollower, FediRemoteState, FediReply
from fedi.services import refresher
from fedi.services.remote_lists import LIST_CHECK_EVERY
from fedi.tasks import refresh_due_remotes
from fedi.tests.fakes import A_PUBLIC_ADDRESS, HeaderDrip, streamed_answer
from fedi.utils import FETCH_MAX_BYTES

NOTE = "https://remote.example/notes/list-1/"


@override_settings(FEDI_SIGNED_FETCH_ENABLED=False)
class RefresherReadBoundsTests(TestCase):
    def setUp(self):
        judged = patch.object(refresher, "checked_addresses", return_value=[A_PUBLIC_ADDRESS])
        judged.start()
        self.addCleanup(judged.stop)

    def test_a_document_is_read_through_the_cap(self):
        with patch.object(
            refresher, "signed_get", return_value=streamed_answer(b'{"type": "Note"}')
        ):
            status, data, _resp = refresher._http_get_ap(NOTE)

        self.assertEqual((status, data), (200, {"type": "Note"}))

    def test_an_answer_past_the_cap_is_no_document(self):
        too_much = b'{"type": "Note", "content": "' + b"x" * FETCH_MAX_BYTES + b'"}'
        with patch.object(refresher, "signed_get", return_value=streamed_answer(too_much)):
            status, data, _resp = refresher._http_get_ap(NOTE)

        self.assertEqual((status, data), (200, None))

    def test_a_small_compressed_answer_is_never_inflated_past_the_cap(self):
        squeezed = gzip.compress(b'{"content": "' + b"x" * (32 * FETCH_MAX_BYTES) + b'"}')
        tracemalloc.start()
        try:
            with patch.object(
                refresher, "signed_get", return_value=streamed_answer(squeezed, encoding="gzip")
            ):
                _status, data, _resp = refresher._http_get_ap(NOTE)
            _now, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()

        self.assertIsNone(data)
        self.assertLess(peak, 4 * FETCH_MAX_BYTES)

    def test_an_answer_nested_past_what_json_can_read_is_no_document(self):
        answer = streamed_answer(b"[" * 20_000)
        with patch.object(refresher, "signed_get", return_value=answer):
            status, data, _resp = refresher._http_get_ap(NOTE)

        self.assertEqual((status, data), (200, None))

    def test_a_peer_answering_past_what_json_can_read_is_backed_off_and_the_sweep_goes_on(self):
        cache.clear()
        self.addCleanup(cache.clear)
        now = timezone.now()
        evil, good = (
            FediRemoteState.objects.create(
                ap_id=f"https://{host}/users/eve",
                kind=FediRemoteState.ACTOR,
                host=host,
                next_retry_at=now - timedelta(minutes=1),
            )
            for host in ("evil.example", "good.example")
        )
        person = {"id": good.ap_id, "type": "Person", "inbox": f"{good.ap_id}/inbox"}
        answers = {
            evil.ap_id: lambda: streamed_answer(b"[" * 20_000),
            good.ap_id: lambda: streamed_answer(json.dumps(person).encode()),
        }
        with patch.object(refresher, "signed_get", side_effect=lambda url, **_: answers[url]()):
            refresher.refresh_states([evil, good])

        evil.refresh_from_db()
        good.refresh_from_db()
        self.assertGreater(evil.next_retry_at, now)
        self.assertIsNotNone(good.last_success_at)

    def test_an_answer_whose_headers_drip_is_given_up_with_its_deadline(self):
        with (
            HeaderDrip(seconds=4, body=b'{"type": "Note"}') as peer,
            patch.object(refresher, "checked_addresses", return_value=["127.0.0.1"]),
            patch.object(refresher, "FETCH_BODY_SECONDS", 0.5, create=True),
        ):
            started = time.monotonic()
            status, data, _resp = refresher._http_get_ap(peer.url("/notes/1/"), timeout=0.5)

        self.assertEqual((status, data), (0, None))
        self.assertLess(time.monotonic() - started, 3)


@override_settings(FEDI_SIGNED_FETCH_ENABLED=False)
class OneAnswerCostsOneStateTests(TestCase):
    """Whatever a peer answers, the next state in the sweep is still read."""

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        judged = patch.object(refresher, "checked_addresses", return_value=[A_PUBLIC_ADDRESS])
        judged.start()
        self.addCleanup(judged.stop)
        self.now = timezone.now()
        user = get_user_model().objects.create_user(username="ann", password="pwd")
        profile = user.userprofile
        profile.fedi_enabled = True
        profile.save()
        self.member = user.fediactor

    def state(self, host, kind=FediRemoteState.ACTOR):
        ap_id = f"https://{host}/items/1"
        if kind == FediRemoteState.REPLY:
            FediReply.objects.create(
                parent_note_id=f"https://{host}/notes/1",
                ap_id=ap_id,
                author_actor_id=f"https://{host}/users/a",
                published=self.now,
            )
        return FediRemoteState.objects.create(
            ap_id=ap_id, kind=kind, host=host, next_retry_at=self.now - timedelta(minutes=1)
        )

    def sweep(self, evil_answers, *, kind=FediRemoteState.ACTOR, states=None):
        """Sweep ``[evil, good]``, the first answered with ``evil_answers``, and return both."""
        evil, good = states or (self.state("evil.example", kind), self.state("good.example", kind))
        document = {"id": good.ap_id, "type": "Note", "content": "<p>Fine</p>"}
        answers = {
            evil.ap_id: evil_answers,
            good.ap_id: lambda: streamed_answer(json.dumps(document).encode()),
        }
        with patch.object(refresher, "signed_get", side_effect=lambda url, **_: answers[url]()):
            refresher.refresh_states([evil, good])
        evil.refresh_from_db()
        good.refresh_from_db()
        self.assertIsNotNone(good.last_success_at)
        return evil, good

    @staticmethod
    def retry_after(value):
        answer = streamed_answer(b"")
        answer.status_code = 429
        answer.headers["Retry-After"] = value
        return answer

    def test_a_retry_after_past_any_date_puts_the_next_read_off_a_day(self):
        for kind in (FediRemoteState.ACTOR, FediRemoteState.REPLY):
            with self.subTest(kind=kind):
                FediRemoteState.objects.all().delete()
                FediReply.objects.all().delete()
                cache.clear()

                evil, _good = self.sweep(lambda: self.retry_after("99999999999999"), kind=kind)

                self.assertEqual(evil.error_count, 1)
                self.assertAlmostEqual(
                    evil.next_retry_at,
                    timezone.now() + timedelta(seconds=remote_state.BACKOFF_ASKED_MAX),
                    delta=timedelta(minutes=1),
                )

    def test_a_retry_after_in_the_past_earns_the_ordinary_backoff(self):
        for value in ("-3600", "0"):
            with self.subTest(value=value):
                FediRemoteState.objects.all().delete()
                cache.clear()

                evil, _good = self.sweep(lambda value=value: self.retry_after(value))

                self.assertEqual(evil.error_count, 1)
                self.assertGreater(evil.next_retry_at, timezone.now() + timedelta(seconds=60))

    def test_a_retry_after_within_a_day_is_obeyed(self):
        evil, _good = self.sweep(lambda: self.retry_after("7200"))

        self.assertAlmostEqual(
            evil.next_retry_at, timezone.now() + timedelta(hours=2), delta=timedelta(minutes=1)
        )

    def test_a_validator_no_column_can_hold_is_not_kept(self):
        for header, value in (
            ("ETag", "x" * 300),
            ("ETag", 'W/"a\x00b"'),
            ("Last-Modified", "x" * 300),
            ("Last-Modified", "a\x00b"),
        ):
            with self.subTest(header=header, value=value[:8]):
                FediRemoteState.objects.all().delete()
                cache.clear()

                def answer(header=header, value=value):
                    document = streamed_answer(b'{"type": "Person"}')
                    document.headers[header] = value
                    return document

                evil, _good = self.sweep(answer)

                self.assertIsNotNone(evil.last_success_at)
                self.assertEqual((evil.etag, evil.last_modified), ("", ""))

    def test_a_validator_a_column_can_hold_is_kept(self):
        def answer():
            document = streamed_answer(b'{"type": "Person"}')
            document.headers["ETag"] = "x" * 255
            document.headers["Last-Modified"] = "Tue, 03 Nov 2026 10:00:00 GMT"
            return document

        evil, _good = self.sweep(answer)

        self.assertEqual(evil.etag, "x" * 255)
        self.assertEqual(evil.last_modified, "Tue, 03 Nov 2026 10:00:00 GMT")

    def backed_off_and_untouched(self, document, kind=FediRemoteState.REPLY):
        evil, _good = self.sweep(lambda: streamed_answer(json.dumps(document).encode()), kind=kind)
        self.assertEqual(evil.error_count, 1)
        self.assertGreater(evil.next_retry_at, timezone.now())
        self.assertIsNone(evil.last_success_at)
        return evil

    def test_an_answer_whose_content_is_no_text_is_no_document(self):
        for content in (123, ["x"], {"a": 1}):
            with self.subTest(content=content):
                FediRemoteState.objects.all().delete()
                FediReply.objects.all().delete()
                cache.clear()

                evil = self.backed_off_and_untouched({"type": "Note", "content": content})

                self.assertEqual(FediReply.objects.get(ap_id=evil.ap_id).content_html, "")

    def test_an_answer_holding_text_no_database_can_store_is_no_document(self):
        for field, value in (
            ("content", "a\ud800b"),
            ("content", "a\x00b"),
            ("summary", "a\ud800b"),
            ("summary", "a\x00b"),
        ):
            with self.subTest(field=field, value=value):
                FediRemoteState.objects.all().delete()
                FediReply.objects.all().delete()
                cache.clear()

                evil = self.backed_off_and_untouched({"type": "Note", field: value})

                reply = FediReply.objects.get(ap_id=evil.ap_id)
                self.assertEqual((reply.raw, reply.content_html), ({}, ""))

    def test_a_profile_holding_text_no_database_can_store_changes_no_follower(self):
        for name in ("Eve\ud800", "Eve\x00"):
            with self.subTest(name=name):
                FediRemoteState.objects.all().delete()
                FediFollower.objects.all().delete()
                cache.clear()
                evil, good = self.state("evil.example"), self.state("good.example")
                follower = FediFollower.objects.create(
                    actor=self.member,
                    remote_actor_id=evil.ap_id,
                    inbox="https://evil.example/inbox",
                    display_name="Eve",
                )
                document = json.dumps({"type": "Person", "name": name}).encode()

                evil, _good = self.sweep(lambda d=document: streamed_answer(d), states=(evil, good))

                self.assertEqual(evil.error_count, 1)
                follower.refresh_from_db()
                self.assertEqual(follower.display_name, "Eve")

    def failing_for(self, evil, *, then=lambda: None):
        """Stand in for a refresh that raises on ``evil`` and reads anything else."""
        real = refresher.refresh_actor

        def refresh(iri, *, budget_remaining=None):
            if iri == evil.ap_id:
                then()
                raise RuntimeError("anything at all")
            return real(iri, budget_remaining=budget_remaining)

        return refresh

    def test_whatever_a_refresh_raises_the_next_state_is_read_and_this_one_backed_off(self):
        evil, good = self.state("evil.example"), self.state("good.example")
        with (
            patch.object(refresher, "refresh_actor", self.failing_for(evil)),
            self.assertLogs("fedi.services.refresher", level="ERROR"),
        ):
            evil, _good = self.sweep(None, states=(evil, good))

        self.assertEqual(evil.error_count, 1)
        self.assertGreater(evil.next_retry_at, timezone.now())

    def test_a_refresh_that_raised_is_backed_off_from_what_the_database_holds(self):
        evil, good = self.state("evil.example"), self.state("good.example")
        counted_meanwhile = FediRemoteState.objects.filter(pk=evil.pk)

        with (
            patch.object(
                refresher,
                "refresh_actor",
                self.failing_for(evil, then=lambda: counted_meanwhile.update(error_count=3)),
            ),
            self.assertLogs("fedi.services.refresher", level="ERROR"),
        ):
            evil, _good = self.sweep(None, states=(evil, good))

        self.assertEqual(evil.error_count, 4)

    def test_a_refresh_that_raised_having_deleted_its_state_ends_nothing(self):
        evil, good = self.state("evil.example"), self.state("good.example")
        evil_row = FediRemoteState.objects.filter(pk=evil.pk)
        document = {"id": good.ap_id, "type": "Person"}
        with (
            patch.object(
                refresher, "refresh_actor", self.failing_for(evil, then=lambda: evil_row.delete())
            ),
            patch.object(
                refresher,
                "signed_get",
                side_effect=lambda *_, **__: streamed_answer(json.dumps(document).encode()),
            ),
            self.assertLogs("fedi.services.refresher", level="ERROR"),
        ):
            result = refresher.refresh_states([evil, good])

        self.assertEqual(result["errors"], 1)
        self.assertFalse(evil_row.exists())
        good.refresh_from_db()
        self.assertIsNotNone(good.last_success_at)

    def test_a_row_that_cannot_even_be_backed_off_ends_nothing(self):
        evil, good = self.state("evil.example"), self.state("good.example")
        with (
            patch.object(refresher, "refresh_actor", self.failing_for(evil)),
            patch.object(remote_state, "mark_error", side_effect=RuntimeError("no database")),
            patch.object(
                refresher,
                "signed_get",
                side_effect=lambda *_, **__: streamed_answer(
                    json.dumps({"id": good.ap_id, "type": "Person"}).encode()
                ),
            ),
            self.assertLogs("fedi.services.refresher", level="ERROR"),
        ):
            refresher.refresh_states([evil, good])

        good.refresh_from_db()
        self.assertIsNotNone(good.last_success_at)

    def test_a_list_check_that_raised_keeps_its_days_pace(self):
        evil = self.state("evil.example", FediRemoteState.NOTE)
        with (
            patch.object(refresher, "refresh_list_note", side_effect=RuntimeError("anything")),
            self.assertLogs("fedi.services.refresher", level="ERROR"),
        ):
            refresher.refresh_states([evil])

        evil.refresh_from_db()
        self.assertAlmostEqual(
            evil.next_retry_at, timezone.now() + LIST_CHECK_EVERY, delta=timedelta(minutes=1)
        )

    def test_a_reply_read_by_hand_that_raises_leaves_the_batch_going(self):
        evil, good = (
            self.state("evil.example", FediRemoteState.REPLY),
            self.state("good.example", FediRemoteState.REPLY),
        )
        document = {"id": good.ap_id, "type": "Note", "content": "<p>Fine</p>"}
        real = refresher.refresh_reply

        def refresh(iri, *, budget_remaining=None):
            if iri == evil.ap_id:
                raise RuntimeError("anything at all")
            return real(iri, budget_remaining=budget_remaining)

        with (
            patch.object(refresher, "refresh_reply", refresh),
            patch.object(
                refresher,
                "signed_get",
                side_effect=lambda *_, **__: streamed_answer(json.dumps(document).encode()),
            ),
            self.assertLogs("fedi.services.refresher", level="ERROR"),
        ):
            result = refresher.refresh_recent_replies(days=0)

        self.assertEqual(result["errors"], 1)
        evil.refresh_from_db()
        self.assertEqual(evil.error_count, 1)
        self.assertEqual(FediReply.objects.get(ap_id=good.ap_id).content_html, "<p>Fine</p>")

    def test_the_sweep_task_survives_a_refresh_that_raises(self):
        evil, good = self.state("evil.example"), self.state("good.example")
        document = {"id": good.ap_id, "type": "Person"}
        with (
            patch.object(refresher, "refresh_actor", self.failing_for(evil)),
            patch.object(
                refresher,
                "signed_get",
                side_effect=lambda *_, **__: streamed_answer(json.dumps(document).encode()),
            ),
            self.assertLogs("fedi.services.refresher", level="ERROR"),
        ):
            outcome = refresh_due_remotes.apply()

        self.assertTrue(outcome.successful())
        good.refresh_from_db()
        self.assertIsNotNone(good.last_success_at)
