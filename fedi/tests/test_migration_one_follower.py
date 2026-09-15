"""What ``fedi.0045`` keeps when a peer has more than one follower row.

It deletes rows, and it runs once against a database nobody can inspect
afterwards. The delivery rows hanging off a follower are the reason to exercise
it: they are cascaded away with whichever row goes, and a delivery that says the
peer received a post is the one record that stops it being sent a second time.
"""

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase
from django.utils import timezone

BEFORE = [("fedi", "0044_a_farewell_that_outlives_the_account")]
AFTER = [("fedi", "0045_one_follower_per_actor")]

PEER = "https://remote.example/users/bob"


class OneFollowerPerActorTests(TransactionTestCase):
    def setUp(self):
        executor = MigrationExecutor(connection)
        executor.migrate(BEFORE)
        executor.loader.build_graph()
        self.old_apps = executor.loader.project_state(BEFORE).apps
        self.actor = self.make_actor()

    def tearDown(self):
        # Leave the database where every other test expects to find it.
        executor = MigrationExecutor(connection)
        executor.loader.build_graph()
        executor.migrate(executor.loader.graph.leaf_nodes())

    def run_migration(self):
        executor = MigrationExecutor(connection)
        executor.loader.build_graph()
        executor.migrate(AFTER)
        return executor.loader.project_state(AFTER).apps

    def make_actor(self):
        User = self.old_apps.get_model("auth", "User")
        FediActor = self.old_apps.get_model("fedi", "FediActor")
        user = User.objects.create(username="ana")
        return FediActor.objects.create(
            user=user,
            actor_id="https://example.com/users/ana",
            inbox_url="https://example.com/users/ana/inbox",
            outbox_url="https://example.com/users/ana/outbox",
            followers_url="https://example.com/users/ana/followers",
            following_url="https://example.com/users/ana/following",
        )

    def make_follower(self, state, *, inbox=f"{PEER}/inbox", display_name="", peer=PEER):
        FediFollower = self.old_apps.get_model("fedi", "FediFollower")
        row = FediFollower.objects.create(
            actor=self.actor,
            remote_actor_id=peer,
            inbox=inbox,
            display_name=display_name,
            state=state,
        )
        # `updated_at` is auto_now, and the rule reads it, so a row written
        # second has to be written as such rather than in the same microsecond.
        FediFollower.objects.filter(pk=row.pk).update(updated_at=timezone.now())
        return FediFollower.objects.get(pk=row.pk)

    def make_activity(self, number):
        FediActivity = self.old_apps.get_model("fedi", "FediActivity")
        ap_id = f"https://example.com/activities/{number}"
        return FediActivity.objects.create(
            actor=self.actor, ap_id=ap_id, type="Create", payload={"id": ap_id}
        )

    def make_delivery(self, activity, follower, status):
        FediDelivery = self.old_apps.get_model("fedi", "FediDelivery")
        return FediDelivery.objects.create(activity=activity, follower=follower, status=status)

    def test_a_request_still_waiting_loses_to_one_that_was_answered(self):
        # Written second, so recency alone would have taken it, and the peer
        # would have gone from being a follower to having asked to be one.
        settled = self.make_follower("accepted")
        self.make_follower("pending")

        apps = self.run_migration()
        FediFollower = apps.get_model("fedi", "FediFollower")

        self.assertEqual([row.pk for row in FediFollower.objects.all()], [settled.pk])

    def test_a_refusal_written_last_is_the_last_word(self):
        self.make_follower("accepted")
        refused = self.make_follower("blocked")

        apps = self.run_migration()
        FediFollower = apps.get_model("fedi", "FediFollower")

        self.assertEqual([row.pk for row in FediFollower.objects.all()], [refused.pk])

    def test_the_survivor_inherits_what_it_has_none_of(self):
        self.make_follower("pending", display_name="Bob")
        self.make_follower("accepted", inbox="", display_name="")

        apps = self.run_migration()
        FediFollower = apps.get_model("fedi", "FediFollower")
        survivor = FediFollower.objects.get()

        self.assertEqual(survivor.inbox, f"{PEER}/inbox")
        self.assertEqual(survivor.display_name, "Bob")

    def test_a_delivery_that_arrived_survives_the_row_it_hung_off(self):
        # Cascaded away, it would take with it the only record that this post
        # reached that inbox, and the next re-drive would send it again.
        activity = self.make_activity(1)
        going = self.make_follower("accepted")
        self.make_delivery(activity, going, "sent")
        self.make_follower("accepted")

        apps = self.run_migration()
        FediDelivery = apps.get_model("fedi", "FediDelivery")
        FediFollower = apps.get_model("fedi", "FediFollower")
        delivery = FediDelivery.objects.get()

        self.assertEqual(delivery.status, "sent")
        self.assertEqual(delivery.follower_id, FediFollower.objects.get().pk)

    def test_where_both_rows_delivered_the_one_that_arrived_is_kept(self):
        activity = self.make_activity(1)
        going = self.make_follower("accepted")
        arrived = self.make_delivery(activity, going, "sent")
        staying = self.make_follower("accepted")
        self.make_delivery(activity, staying, "queued")

        apps = self.run_migration()
        FediDelivery = apps.get_model("fedi", "FediDelivery")

        delivery = FediDelivery.objects.get()
        self.assertEqual(delivery.pk, arrived.pk)
        self.assertEqual(delivery.follower_id, staying.pk)

    def test_two_peers_keep_their_own_rows_and_their_own_deliveries(self):
        activity = self.make_activity(1)
        mine = self.make_follower("accepted")
        theirs = self.make_follower("accepted", peer="https://remote.example/users/carol")
        self.make_delivery(activity, mine, "sent")
        self.make_delivery(activity, theirs, "queued")

        apps = self.run_migration()
        FediFollower = apps.get_model("fedi", "FediFollower")
        FediDelivery = apps.get_model("fedi", "FediDelivery")

        self.assertCountEqual(
            FediFollower.objects.values_list("pk", flat=True), [mine.pk, theirs.pk]
        )
        self.assertEqual(FediDelivery.objects.count(), 2)
