"""An edit reaches a follower who never had the post as the post itself.

Takahe and Mastodon drop an ``Update`` naming a post they do not hold. So a
follower whose server was down for every try of the ``Create``, who arrived after
the catch-up, or who follows a member who turned federation on late, would never
see the post however often it changed. ``FediReach`` remembers that a
send landed on a server; until one has, every send of the post there is a
``Create``.
"""

from unittest.mock import Mock, patch

from celery.exceptions import Retry
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings

from fedi import tasks
from fedi.models import FediActivity, FediDelivery, FediFollower, FediReach
from fedi.services.profiles import forget_remote_actor
from fedi.utils import enqueue_fanout, holds

NOTE_ID = "https://example.com/notes/1"
PUBLISHED = "2026-09-01T10:00:00+00:00"
EDITED = "2026-09-17T20:55:57+00:00"


def _landed():
    return Mock(status_code=202)


def _down():
    return Mock(status_code=503, text="Service Unavailable")


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class DeliveryReachedTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user(username="alice", password="pwd")
        cls.actor = cls.user.fediactor

    def _follower(self, name="bob"):
        return FediFollower.objects.create(
            actor=self.actor,
            remote_actor_id=f"https://peer.example/users/{name}",
            inbox=f"https://peer.example/users/{name}/inbox",
            state=FediFollower.ACCEPTED,
        )

    def _post(self):
        return FediActivity.objects.create(
            actor=self.actor,
            ap_id="https://example.com/activities/1",
            type="Create",
            payload={
                "id": "https://example.com/activities/1",
                "type": "Create",
                "actor": self.actor.actor_id,
                "published": PUBLISHED,
                "object": {"id": NOTE_ID, "type": "Note", "published": PUBLISHED},
            },
        )

    def _edit(self, act):
        act.type = "Update"
        act.payload = {
            **act.payload,
            "type": "Update",
            "updated": EDITED,
            "object": {**act.payload["object"], "updated": EDITED},
        }
        act.save(update_fields=["type", "payload"])

    def _fan_out(self, act):
        with patch.object(tasks.deliver_activity, "delay") as delay:
            enqueue_fanout(act)
        return [c.args for c in delay.call_args_list]

    def _send(self, activity_id, follower_id, delivery_id, answer=_landed):
        with patch.object(tasks, "post_activity", return_value=answer()) as post:
            tasks.deliver_activity(activity_id, follower_id, delivery_id)
        return post.call_args.args[2]

    def test_an_edit_reaches_a_follower_the_first_send_missed_as_a_create(self):
        fol = self._follower()
        act = self._post()
        [queued] = self._fan_out(act)
        with self.assertRaises(Retry):
            self._send(*queued, answer=_down)

        self._edit(act)
        [queued] = self._fan_out(act)
        sent = self._send(*queued)

        self.assertEqual(sent["type"], "Create")
        self.assertNotIn("updated", sent)
        self.assertNotIn("updated", sent["object"])
        delivery = FediDelivery.objects.get(activity=act, follower=fol)
        self.assertEqual(delivery.status, FediDelivery.SENT)
        self.assertTrue(holds(act, fol.remote_actor_id))

    def test_a_follower_already_reached_gets_the_update(self):
        self._follower()
        act = self._post()
        [queued] = self._fan_out(act)
        self.assertEqual(self._send(*queued)["type"], "Create")

        self._edit(act)
        [queued] = self._fan_out(act)
        sent = self._send(*queued)

        self.assertEqual(sent["type"], "Update")
        self.assertEqual(sent["object"]["updated"], EDITED)

    def test_a_new_follower_gets_the_post_as_new_at_its_next_change(self):
        act = self._post()
        self.assertEqual(self._fan_out(act), [])

        fol = self._follower()
        self._edit(act)
        [queued] = self._fan_out(act)
        sent = self._send(*queued)

        self.assertEqual(sent["type"], "Create")
        self.assertTrue(holds(act, fol.remote_actor_id))

    def test_a_retry_left_in_the_broker_reads_its_reach_at_send_time(self):
        fol = self._follower()
        act = self._post()
        [queued] = self._fan_out(act)
        # The post is edited while its first send still waits in the broker:
        # that send carries the edit, to a follower who has no copy of the post.
        self._edit(act)
        self.assertEqual(self._send(*queued)["type"], "Create")

        # Another send has since landed, and a retry still queued from before it
        # runs: the follower holds the post now, so it is told of the edit.
        delivery = FediDelivery.objects.get(activity=act, follower=fol)
        delivery.status = FediDelivery.QUEUED
        delivery.save(update_fields=["status"])
        self.assertEqual(self._send(*queued)["type"], "Update")

    def test_a_new_fanout_never_forgets_a_reach(self):
        fol = self._follower()
        act = self._post()
        [queued] = self._fan_out(act)
        self._send(*queued)

        self._edit(act)
        self._fan_out(act)

        delivery = FediDelivery.objects.get(activity=act, follower=fol)
        self.assertEqual(delivery.status, FediDelivery.QUEUED)
        self.assertTrue(holds(act, fol.remote_actor_id))

    def test_a_send_queued_before_federation_was_turned_off_stays_here(self):
        fol = self._follower()
        act = self._post()
        [queued] = self._fan_out(act)
        profile = self.user.userprofile
        profile.fedi_enabled = False
        profile.save()

        with patch.object(tasks, "post_activity") as post:
            self.assertFalse(tasks.deliver_activity(*queued))

        post.assert_not_called()
        delivery = FediDelivery.objects.get(activity=act, follower=fol)
        self.assertEqual(delivery.status, FediDelivery.FAILED)
        self.assertFalse(holds(act, fol.remote_actor_id))

    def test_a_withdrawal_still_leaves_with_federation_off(self):
        self._follower()
        act = self._post()
        [queued] = self._fan_out(act)
        act.type = "Delete"
        act.payload = {**act.payload, "type": "Delete", "object": NOTE_ID}
        act.save(update_fields=["type", "payload"])
        profile = self.user.userprofile
        profile.fedi_enabled = False
        profile.save()

        self.assertEqual(self._send(*queued)["type"], "Delete")

    def test_a_send_landed_by_a_worker_older_than_its_reach_still_counts(self):
        fol = self._follower()
        act = self._post()
        [queued] = self._fan_out(act)
        # What a worker still running the code before ``FediReach`` leaves behind,
        # between the migration and its restart.
        FediDelivery.objects.filter(activity=act, follower=fol).update(status=FediDelivery.SENT)

        self._edit(act)
        [queued] = self._fan_out(act)

        self.assertEqual(self._send(*queued)["type"], "Update")

    def test_a_follower_who_leaves_and_comes_back_gets_the_next_edit_as_one(self):
        first = self._follower()
        act = self._post()
        [queued] = self._fan_out(act)
        self._send(*queued)
        # An Undo of the Follow, a Block or a domain block takes the row and
        # every delivery on it; the server keeps the post it was sent.
        first.delete()

        self._follower()
        self._edit(act)
        [queued] = self._fan_out(act)
        sent = self._send(*queued)

        self.assertEqual(sent["type"], "Update")
        self.assertEqual(sent["object"]["updated"], EDITED)

    def test_a_follower_spelt_with_a_slash_is_still_the_account_it_reached(self):
        first = self._follower()
        act = self._post()
        [queued] = self._fan_out(act)
        self._send(*queued)
        first.delete()

        FediFollower.objects.create(
            actor=self.actor,
            remote_actor_id=f"{first.remote_actor_id}/",
            inbox=first.inbox,
            state=FediFollower.ACCEPTED,
        )
        self._edit(act)
        [queued] = self._fan_out(act)

        self.assertEqual(self._send(*queued)["type"], "Update")

    def test_another_account_of_a_server_holding_the_post_gets_the_edit_as_one(self):
        bob = self._follower("bob")
        act = self._post()
        [queued] = self._fan_out(act)
        self._send(*queued)
        bob.delete()

        self._follower("carol")
        self._edit(act)
        [queued] = self._fan_out(act)

        self.assertEqual(self._send(*queued)["type"], "Update")

    def test_an_account_of_another_server_is_still_sent_the_post_as_new(self):
        self._follower("bob")
        act = self._post()
        [queued] = self._fan_out(act)
        self._send(*queued)

        elsewhere = FediFollower.objects.create(
            actor=self.actor,
            remote_actor_id="https://other.example/users/carol",
            inbox="https://other.example/users/carol/inbox",
            state=FediFollower.ACCEPTED,
        )
        self._edit(act)
        sent = {queued[1]: self._send(*queued) for queued in self._fan_out(act)}

        self.assertEqual(sent[elsewhere.id]["type"], "Create")

    def test_an_account_gone_leaves_no_reach_naming_it(self):
        bob = self._follower("bob")
        act = self._post()
        [queued] = self._fan_out(act)
        self._send(*queued)

        forget_remote_actor(bob.remote_actor_id)

        self.assertFalse(
            FediReach.objects.filter(activity=act).exclude(server="peer.example").exists()
        )
        self.assertTrue(holds(act, "https://peer.example/users/carol"))

    def test_a_returning_follower_is_caught_up_on_an_edit_made_while_away(self):
        bob = self._follower()
        held = self._post()
        [queued] = self._fan_out(held)
        self._send(*queued)
        bob.delete()
        self._edit(held)
        never = FediActivity.objects.create(
            actor=self.actor,
            ap_id="https://example.com/activities/2",
            type="Create",
            payload={
                "id": "https://example.com/activities/2",
                "type": "Create",
                "actor": self.actor.actor_id,
                "published": PUBLISHED,
                "object": {"id": "https://example.com/notes/2", "type": "Note"},
            },
        )

        bob = self._follower()
        with patch.object(tasks.deliver_activity, "apply_async") as caught_up:
            tasks.backfill_posts(bob.id)
        sent = {}
        for call in caught_up.call_args_list:
            with patch.object(tasks, "post_activity", return_value=_landed()) as post:
                tasks.deliver_activity(*call.kwargs["args"], **call.kwargs.get("kwargs", {}))
            sent[call.kwargs["args"][0]] = post.call_args.args[2]

        self.assertEqual(sent[held.id]["type"], "Update")
        self.assertEqual(sent[held.id]["object"]["updated"], EDITED)
        self.assertEqual(sent[never.id]["type"], "Create")
