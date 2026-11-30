"""A delivery that failed waits, and no two of them wait exactly the same time; one refused for
good is not sent again.
"""

from itertools import product
from types import SimpleNamespace
from unittest.mock import patch

from celery.exceptions import Retry
from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase, override_settings

from fedi.models import FediActivity, FediDelivery, FediFollower
from fedi.tasks import (
    BACKOFF_BASE,
    MAX_BACKOFF_S,
    _calc_backoff,
    deliver_activity,
    send_to_actor,
    send_undo_follow,
)
from fedi.utils import HttpSignatureError

REMOTE = "https://remote.example/users/bob"
INBOX = "https://remote.example/inbox"
# Mastodon's line: a 4xx is final unless it asks to come back; of the 5xx, only 501.
FINAL = (400, 403, 404, 410, 422, 501)
WORTH_ANOTHER_TRY = (None, 401, 408, 429, 500, 502, 503)
# A status and whether asking again may change it, as ``fetch_actor`` says.
REFUSALS = ((410, False), (403, False), (503, True), (429, True))


class DeliveryBackoffTests(SimpleTestCase):
    def test_calc_backoff_jitter(self):
        # ``fedi.tasks.random`` is the stdlib module itself: the patch covers every caller while
        # it is open.
        with patch("fedi.tasks.random.uniform", return_value=1.1):
            countdown = _calc_backoff(3)

        self.assertEqual(countdown, min(MAX_BACKOFF_S, int(round((BACKOFF_BASE**3) * 1.1))))


def answered(status):
    answer = None if status is None else SimpleNamespace(status_code=status, text="why")
    return patch("fedi.tasks.post_activity", return_value=answer)


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class RefusedForGoodTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.actor = get_user_model().objects.create_user("alice", password="x").fediactor
        cls.activity = FediActivity.objects.create(
            actor=cls.actor,
            ap_id="https://example.com/activities/1",
            type="Accept",
            payload={"id": "https://example.com/activities/1", "type": "Accept"},
            visibility="public",
        )
        cls.follower = FediFollower.objects.create(
            actor=cls.actor, remote_actor_id=REMOTE, inbox=INBOX, state=FediFollower.ACCEPTED
        )

    def setUp(self):
        fetched = patch("fedi.tasks.fetch_actor", return_value={"id": REMOTE, "inbox": INBOX})
        fetched.start()
        self.addCleanup(fetched.stop)

    def test_a_follower_s_server_is_not_asked_again_once_it_refused_for_good(self):
        for status in FINAL:
            with (
                self.subTest(status=status),
                answered(status),
                patch.object(deliver_activity, "retry", side_effect=Retry()) as retry,
            ):
                FediDelivery.objects.all().delete()
                self.assertIs(deliver_activity(self.activity.id, self.follower.id), False)

                retry.assert_not_called()
                row = FediDelivery.objects.get()
                self.assertEqual(
                    (row.status, row.last_http_status, row.retry_count, row.last_error),
                    (FediDelivery.FAILED, status, 1, "why"),
                )

    def test_a_follower_s_server_failing_for_now_is_asked_again(self):
        for status in WORTH_ANOTHER_TRY:
            with (
                self.subTest(status=status),
                answered(status),
                patch.object(deliver_activity, "retry", side_effect=Retry()) as retry,
                self.assertRaises(Retry),
            ):
                FediDelivery.objects.all().delete()
                deliver_activity(self.activity.id, self.follower.id)

            retry.assert_called_once()
            self.assertEqual(FediDelivery.objects.get().status, FediDelivery.QUEUED)

    def test_a_send_to_one_account_stops_on_a_final_refusal_only(self):
        payload = {"type": "Like", "id": "https://example.com/likes/1"}
        undo = (self.actor.id, REMOTE, "https://example.com/users/alice#follows/1")
        # Refused when its account is read, or when the activity is posted.
        refusals = {
            "fetch": lambda status, temporary: patch(
                "fedi.tasks.fetch_actor",
                side_effect=HttpSignatureError(status=status, temporary=temporary),
            ),
            "post": lambda status, _temporary: answered(status),
        }
        for task, args in (
            (send_to_actor, (self.actor.id, REMOTE, payload)),
            (send_undo_follow, undo),
        ):
            for (step, refusal), (status, retried) in product(refusals.items(), REFUSALS):
                with (
                    self.subTest(task=task.name, step=step, status=status, temporary=retried),
                    refusal(status, retried),
                    patch.object(task, "retry", side_effect=Retry()) as retry,
                ):
                    try:
                        task(*args)
                    except Retry:
                        pass

                    self.assertEqual(retry.called, retried)

    def test_a_send_whose_account_cannot_be_read_for_good_is_not_tried_again(self):
        # Refused to fetch, an address that is no actor, a document too large: none says "later".
        payload = {"type": "Like", "id": "https://example.com/likes/1"}
        undo = (self.actor.id, REMOTE, "https://example.com/users/alice#follows/1")
        for task, args in (
            (send_to_actor, (self.actor.id, REMOTE, payload)),
            (send_undo_follow, undo),
        ):
            for status in (None, 200):
                with (
                    self.subTest(task=task.name, status=status),
                    patch("fedi.tasks.fetch_actor", side_effect=HttpSignatureError(status=status)),
                    patch.object(task, "retry", side_effect=Retry()) as retry,
                ):
                    self.assertIs(task(*args), False)

                    retry.assert_not_called()

    def test_a_follower_whose_account_cannot_be_read_waits_only_while_that_may_pass(self):
        inboxless = FediFollower.objects.create(
            actor=self.actor,
            remote_actor_id="https://other.example/users/carol",
            inbox="",
            state=FediFollower.ACCEPTED,
        )
        for temporary, status in ((True, FediDelivery.QUEUED), (False, FediDelivery.FAILED)):
            with (
                self.subTest(temporary=temporary),
                patch(
                    "fedi.tasks.fetch_actor",
                    side_effect=HttpSignatureError("not asked for now", temporary=temporary),
                ),
                patch.object(deliver_activity, "retry", side_effect=Retry()) as retry,
            ):
                FediDelivery.objects.all().delete()
                try:
                    deliver_activity(self.activity.id, inboxless.id)
                except Retry:
                    pass

                self.assertEqual(retry.called, temporary)
                self.assertEqual(FediDelivery.objects.get().status, status)
