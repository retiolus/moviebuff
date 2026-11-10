"""The Deletes the fanout swallowed, and the pass that gets them out.

Before `enqueue_fanout` learned that a withdrawal is not an announcement, a
`Delete` of a note an import had written was dropped where it stood. The rows
are still here and still undelivered; these are the rules the command that
picks them up goes by.
"""

import json
from io import StringIO
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase, override_settings

from fedi.models import FediActivity, FediDelivery, FediFollower

PEER = "https://remote.example/users/bob"


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class ResendWithdrawalsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.user = User.objects.create_user(username="alice", password="pwd")
        cls.actor = cls.user.fediactor
        cls.follower = FediFollower.objects.create(
            actor=cls.actor,
            remote_actor_id=PEER,
            inbox=f"{PEER}/inbox",
            state=FediFollower.ACCEPTED,
        )

    def activity(self, type_="Delete", backfilled=True, suffix="1"):
        return FediActivity.objects.create(
            actor=self.actor,
            ap_id=f"https://example.com/activities/{suffix}",
            type=type_,
            payload={
                "id": f"https://example.com/activities/{suffix}",
                "type": type_,
                "object": {"id": f"https://example.com/notes/{suffix}", "type": "Note"},
            },
            backfilled=backfilled,
        )

    def run_command(self, *args):
        out = StringIO()
        call_command("resend_withdrawals", *args, stdout=out)
        return json.loads(out.getvalue())

    def test_a_swallowed_withdrawal_is_listed(self):
        swallowed = self.activity()

        report = self.run_command()

        self.assertEqual(report["count"], 1)
        self.assertEqual(report["withdrawals"][0]["activity"], swallowed.id)
        self.assertEqual(report["withdrawals"][0]["actor"], "alice")

    def test_listing_sends_nothing(self):
        """The default has to be the harmless one: these post months late."""
        self.activity()

        report = self.run_command()

        self.assertFalse(report["sent"])
        self.assertEqual(FediDelivery.objects.count(), 0)

    def test_send_hands_it_back_to_the_fanout(self):
        swallowed = self.activity()

        with patch("fedi.tasks.deliver_activity.delay") as delivering:
            report = self.run_command("--send")

        self.assertTrue(report["sent"])
        self.assertEqual(delivering.call_count, 1)
        self.assertEqual(report["withdrawals"][0]["deliveries"], 1)
        self.assertEqual(
            FediDelivery.objects.filter(activity=swallowed, follower=self.follower).count(), 1
        )

    def test_a_second_run_finds_nothing_left(self):
        """Safe to re-run, and by the query rather than by a promise."""
        self.activity()

        with patch("fedi.tasks.deliver_activity.delay") as delivering:
            self.run_command("--send")
            again = self.run_command("--send")

        self.assertEqual(again["count"], 0)
        self.assertEqual(delivering.call_count, 1)
        self.assertEqual(FediDelivery.objects.count(), 1)

    def test_an_announcement_is_left_alone(self):
        """A backfilled Create is held back on purpose, and stays held back."""
        self.activity(type_="Create")

        self.assertEqual(self.run_command()["count"], 0)

    def test_a_withdrawal_that_was_delivered_is_left_alone(self):
        delivered = self.activity()
        FediDelivery.objects.create(
            activity=delivered, follower=self.follower, status=FediDelivery.SENT
        )

        self.assertEqual(self.run_command()["count"], 0)

    def test_a_withdrawal_nobody_is_following_is_left_alone(self):
        self.follower.delete()
        self.activity()

        self.assertEqual(self.run_command()["count"], 0)

    def test_another_member_is_not_swept_in(self):
        self.activity()

        self.assertEqual(self.run_command("--actor", "carol")["count"], 0)
