"""A post a peer never received has to be recoverable, not merely logged."""

import json
from datetime import timedelta
from io import StringIO
from types import SimpleNamespace
from unittest.mock import Mock, patch

from celery.exceptions import Retry
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.db import IntegrityError, transaction
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from fedi.models import FediActivity, FediDelivery, FediFollower
from fedi.tasks import MAX_BACKOFF_S, _calc_backoff, deliver_activity
from fedi.utils import enqueue_fanout


class BackoffTests(SimpleTestCase):
    def test_the_wait_never_outlasts_the_brokers_patience(self):
        # A countdown is an ETA, and past the broker's visibility timeout the
        # message is handed to a second worker instead of waiting.
        self.assertLessEqual(_calc_backoff(20), MAX_BACKOFF_S)

    def test_the_first_waits_are_still_short(self):
        self.assertLess(_calc_backoff(1), 10)


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class DeliveryRetryTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.user = User.objects.create_user(username="alice", password="pwd")
        profile = cls.user.userprofile
        profile.fedi_enabled = True
        profile.save()
        cls.actor = cls.user.fediactor
        cls.follower = FediFollower.objects.create(
            actor=cls.actor,
            remote_actor_id="https://remote.example/users/bob",
            inbox="https://remote.example/users/bob/inbox",
            state=FediFollower.ACCEPTED,
        )
        cls.activity = FediActivity.objects.create(
            actor=cls.actor,
            ap_id="https://example.com/activities/1",
            type="Create",
            payload={"id": "https://example.com/activities/1", "type": "Create"},
        )

    def test_a_refused_delivery_is_retried_once_on_the_wait_it_recorded(self):
        refused = Mock(status_code=503, text="try later")
        with (
            patch.object(deliver_activity, "retry", side_effect=Retry()) as retry,
            patch("fedi.tasks.post_activity", return_value=refused),
            patch("fedi.tasks.log_evt") as logged,
        ):
            with self.assertRaises(Retry):
                deliver_activity(self.activity.id, self.follower.id)

        # Twice would mean the ordinary failure went through the handler meant
        # for surprises, on a wait counted from somewhere else.
        self.assertEqual(retry.call_count, 1)
        delivery = FediDelivery.objects.get()
        self.assertEqual(retry.call_args.kwargs["countdown"], delivery.next_backoff_s)
        events = [call.args[0] for call in logged.call_args_list]
        self.assertNotIn("delivery.exception", events)


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class RedeliverCommandTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.user = User.objects.create_user(username="alice", password="pwd")
        profile = cls.user.userprofile
        profile.fedi_enabled = True
        profile.save()
        cls.actor = cls.user.fediactor
        cls.follower = FediFollower.objects.create(
            actor=cls.actor,
            remote_actor_id="https://remote.example/users/bob",
            inbox="https://remote.example/users/bob/inbox",
            state=FediFollower.ACCEPTED,
        )
        cls.activity = FediActivity.objects.create(
            actor=cls.actor,
            ap_id="https://example.com/activities/1",
            type="Create",
            payload={"id": "https://example.com/activities/1", "type": "Create"},
        )

    def make_delivery(self, status, *, minutes_old, retry_count=8):
        delivery = FediDelivery.objects.create(
            activity=self.activity,
            follower=self.follower,
            status=status,
            retry_count=retry_count,
            last_error="peer was down",
        )
        # `updated_at` is auto_now, so age has to be written past the model.
        FediDelivery.objects.filter(pk=delivery.pk).update(
            updated_at=timezone.now() - timedelta(minutes=minutes_old)
        )
        return delivery

    def run_command(self, *args):
        out = StringIO()
        with patch("fedi.tasks.deliver_activity.delay") as queued:
            call_command("redeliver", *args, stdout=out)
        return json.loads(out.getvalue()), queued

    def test_a_delivery_that_gave_up_is_put_back_with_a_whole_window(self):
        delivery = self.make_delivery(FediDelivery.FAILED, minutes_old=180)

        report, queued = self.run_command()

        self.assertEqual(report["count"], 1)
        # Named, so the answer lands on the row that was re-driven and not on
        # whichever of the pair happens to be oldest.
        queued.assert_called_once_with(self.activity.id, self.follower.id, delivery.id)
        delivery.refresh_from_db()
        self.assertEqual(delivery.status, FediDelivery.QUEUED)
        self.assertEqual(delivery.retry_count, 0)

    def test_a_queued_delivery_nothing_is_running_any_more_is_put_back(self):
        self.make_delivery(FediDelivery.QUEUED, minutes_old=180, retry_count=2)

        report, queued = self.run_command()

        self.assertEqual(report["count"], 1)
        queued.assert_called_once()

    def test_a_delivery_still_working_its_way_through_is_left_alone(self):
        self.make_delivery(FediDelivery.QUEUED, minutes_old=5, retry_count=2)

        report, queued = self.run_command()

        self.assertEqual(report["count"], 0)
        queued.assert_not_called()

    def test_one_that_arrived_is_never_sent_twice(self):
        self.make_delivery(FediDelivery.SENT, minutes_old=180)

        report, queued = self.run_command()

        self.assertEqual(report["count"], 0)
        queued.assert_not_called()

    def test_a_dry_run_says_what_it_would_do_and_does_nothing(self):
        delivery = self.make_delivery(FediDelivery.FAILED, minutes_old=180)

        report, queued = self.run_command("--dry-run")

        self.assertEqual(report["count"], 1)
        queued.assert_not_called()
        delivery.refresh_from_db()
        self.assertEqual(delivery.status, FediDelivery.FAILED)

    def test_it_can_be_pointed_at_one_peer(self):
        self.make_delivery(FediDelivery.FAILED, minutes_old=180)

        report, queued = self.run_command("--host", "elsewhere.example")

        self.assertEqual(report["count"], 0)
        queued.assert_not_called()


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class TheRowASendAnswersForTests(TestCase):
    """One row says whether an activity reached a follower, and the send writes on it.

    An edit reuses its activity row, so a note rewritten in March and again in
    September used to leave three rows for the same follower. The task wrote its
    result onto the oldest of them — sent back in January — and left the row the
    fanout had just created queued for ever. The post went out; the books said
    it never did, and a year of those piled up looking like a backlog.
    """

    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.user = User.objects.create_user(username="alice", password="pwd")
        cls.actor = cls.user.fediactor
        cls.follower = FediFollower.objects.create(
            actor=cls.actor,
            remote_actor_id="https://remote.example/users/bob",
            inbox="https://remote.example/users/bob/inbox",
            state=FediFollower.ACCEPTED,
        )
        cls.activity = FediActivity.objects.create(
            actor=cls.actor,
            ap_id="https://example.com/activities/1",
            type="Create",
            payload={"id": "https://example.com/activities/1", "type": "Create"},
        )

    def deliver(self, delivery_id=None):
        """Run the task against a peer that answers, and return what it wrote."""
        response = SimpleNamespace(status_code=202, text="")
        with patch("fedi.tasks.post_activity", return_value=response):
            deliver_activity(self.activity.id, self.follower.id, delivery_id)

    def test_the_pair_cannot_have_a_second_row(self):
        FediDelivery.objects.create(activity=self.activity, follower=self.follower)

        with self.assertRaises(IntegrityError), transaction.atomic():
            FediDelivery.objects.create(activity=self.activity, follower=self.follower)

    def test_the_send_answers_for_the_row_it_was_given(self):
        delivery = FediDelivery.objects.create(activity=self.activity, follower=self.follower)

        self.deliver(delivery.id)

        delivery.refresh_from_db()
        self.assertEqual(delivery.status, FediDelivery.SENT)
        self.assertEqual(delivery.last_http_status, 202)

    def test_a_second_fanout_puts_the_row_it_already_has_back_in_the_queue(self):
        # What an edit does: the same activity goes out again, and the row that
        # said the first send arrived has to say this one has not yet.
        settled = FediDelivery.objects.create(
            activity=self.activity,
            follower=self.follower,
            status=FediDelivery.SENT,
            retry_count=3,
            last_error="peer was down",
        )

        with patch("fedi.tasks.deliver_activity.delay") as queued:
            enqueue_fanout(self.activity)

        self.assertEqual(FediDelivery.objects.count(), 1)
        settled.refresh_from_db()
        self.assertEqual(settled.status, FediDelivery.QUEUED)
        self.assertEqual(settled.retry_count, 0)
        self.assertEqual(settled.last_error, "")
        queued.assert_called_once_with(self.activity.id, self.follower.id, settled.id)

    def test_a_task_from_before_this_answers_on_the_only_row(self):
        # Still in the broker across a deploy: it names no row, and there is now
        # exactly one it could have meant.
        delivery = FediDelivery.objects.create(activity=self.activity, follower=self.follower)

        self.deliver()

        delivery.refresh_from_db()
        self.assertEqual(delivery.status, FediDelivery.SENT)

    def test_a_row_naming_another_pair_is_not_taken_on_its_word(self):
        elsewhere = FediFollower.objects.create(
            actor=self.actor,
            remote_actor_id="https://other.example/users/carol",
            inbox="https://other.example/users/carol/inbox",
            state=FediFollower.ACCEPTED,
        )
        theirs = FediDelivery.objects.create(activity=self.activity, follower=elsewhere)
        mine = FediDelivery.objects.create(activity=self.activity, follower=self.follower)

        self.deliver(theirs.id)

        theirs.refresh_from_db()
        mine.refresh_from_db()
        self.assertIsNone(theirs.last_http_status)
        self.assertEqual(mine.status, FediDelivery.SENT)


class AWithdrawnPostTests(TestCase):
    """What has been taken down goes out once, as a withdrawal, and never again.

    An entry withdrawn rewrites its own activity row: the Delete that announces it
    is the row it deletes, wearing the same ``deleted_at``. So the two facts sit
    on one row, and anything reading the column alone either never withdraws
    anything or republishes everything. A repair pass over the table did the
    second, months after the fact, and the mirror took the note back.
    """

    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.user = User.objects.create_user(username="alice", password="pwd")
        cls.actor = cls.user.fediactor
        FediFollower.objects.create(
            actor=cls.actor,
            remote_actor_id="https://remote.example/users/bob",
            inbox="https://remote.example/users/bob/inbox",
            state=FediFollower.ACCEPTED,
        )

    def an_activity(self, **overrides):
        fields = {
            "actor": self.actor,
            "ap_id": "https://example.com/activities/1",
            "type": "Create",
            "payload": {"id": "https://example.com/activities/1", "type": "Create"},
        }
        fields.update(overrides)
        return FediActivity.objects.create(**fields)

    def test_a_note_taken_down_is_not_sent_again(self):
        activity = self.an_activity(deleted_at=timezone.now(), visibility="deleted")

        with patch("fedi.tasks.deliver_activity.delay"):
            sent = enqueue_fanout(activity)

        self.assertEqual(sent, 0)
        self.assertFalse(FediDelivery.objects.exists())

    def test_the_withdrawal_itself_still_goes_out(self):
        activity = self.an_activity(
            type="Delete",
            deleted_at=timezone.now(),
            visibility="deleted",
            payload={"id": "https://example.com/activities/1", "type": "Delete"},
        )

        with patch("fedi.tasks.deliver_activity.delay"):
            sent = enqueue_fanout(activity)

        self.assertEqual(sent, 1)

    def test_a_post_taken_back_is_not_sent_by_a_queue_that_predates_it(self):
        # The fanout is not the only way in: a retry left in the broker, and
        # `manage.py redeliver`, both arrive holding a row and knowing nothing
        # of what happened to the post since.
        from fedi.tasks import deliver_activity

        activity = self.an_activity(deleted_at=timezone.now(), visibility="deleted")
        follower = FediFollower.objects.get(actor=self.actor)
        delivery = FediDelivery.objects.create(activity=activity, follower=follower)

        with patch("fedi.tasks.post_activity") as sent:
            deliver_activity(activity.id, follower.id, delivery.id)

        delivery.refresh_from_db()
        self.assertEqual(sent.call_count, 0, "a withdrawn post went out anyway")
        self.assertEqual(delivery.status, FediDelivery.FAILED)

    def test_a_withdrawal_still_goes_out_through_the_queue(self):
        from fedi.tasks import deliver_activity

        activity = self.an_activity(
            type="Delete",
            deleted_at=timezone.now(),
            visibility="deleted",
            payload={"id": "https://example.com/activities/1", "type": "Delete"},
        )
        follower = FediFollower.objects.get(actor=self.actor)
        delivery = FediDelivery.objects.create(activity=activity, follower=follower)

        with patch("fedi.tasks.post_activity") as sent:
            sent.return_value = SimpleNamespace(status_code=202, text="")
            deliver_activity(activity.id, follower.id, delivery.id)

        self.assertEqual(sent.call_count, 1, "the withdrawal was held back")

    def test_a_post_still_standing_is_sent(self):
        activity = self.an_activity()

        with patch("fedi.tasks.deliver_activity.delay"):
            sent = enqueue_fanout(activity)

        self.assertEqual(sent, 1)
