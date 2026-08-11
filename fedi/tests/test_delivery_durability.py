"""A post a peer never received has to be recoverable, not merely logged."""

import json
from datetime import timedelta
from io import StringIO
from unittest.mock import Mock, patch

from celery.exceptions import Retry
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone

from fedi.models import FediActivity, FediDelivery, FediFollower
from fedi.tasks import MAX_BACKOFF_S, _calc_backoff, deliver_activity


class BackoffTests(TestCase):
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
    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(username="alice", password="pwd")
        profile = self.user.userprofile
        profile.fedi_enabled = True
        profile.save()
        self.actor = self.user.fediactor
        self.follower = FediFollower.objects.create(
            actor=self.actor,
            remote_actor_id="https://remote.example/users/bob",
            inbox="https://remote.example/users/bob/inbox",
            state=FediFollower.ACCEPTED,
        )
        self.activity = FediActivity.objects.create(
            actor=self.actor,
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
    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(username="alice", password="pwd")
        profile = self.user.userprofile
        profile.fedi_enabled = True
        profile.save()
        self.actor = self.user.fediactor
        self.follower = FediFollower.objects.create(
            actor=self.actor,
            remote_actor_id="https://remote.example/users/bob",
            inbox="https://remote.example/users/bob/inbox",
            state=FediFollower.ACCEPTED,
        )
        self.activity = FediActivity.objects.create(
            actor=self.actor,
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
        queued.assert_called_once_with(self.activity.id, self.follower.id)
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

    def test_a_duplicate_of_something_already_delivered_is_left_alone(self):
        # Fanout can leave a second row for the same activity and follower, and
        # only the first is ever updated. Its twin looks stranded for ever.
        self.make_delivery(FediDelivery.SENT, minutes_old=180)
        self.make_delivery(FediDelivery.QUEUED, minutes_old=180, retry_count=0)

        report, queued = self.run_command()

        self.assertEqual(report["count"], 0)
        queued.assert_not_called()

    def test_it_can_be_pointed_at_one_peer(self):
        self.make_delivery(FediDelivery.FAILED, minutes_old=180)

        report, queued = self.run_command("--host", "elsewhere.example")

        self.assertEqual(report["count"], 0)
        queued.assert_not_called()
