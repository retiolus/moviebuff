"""What ``fedi.0041`` keeps when a pair has more than one delivery row.

It deletes rows, and it runs once against a database nobody can inspect
afterwards, so the rule it applies is exercised here rather than trusted. The
cost of getting it wrong is a post delivered twice: drop the row that recorded
the ``202`` and the next re-drive sends the note to a peer that already has it.
"""

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase

BEFORE = [("fedi", "0041_refile_marks_by_their_series")]
AFTER = [("fedi", "0042_one_delivery_per_follower")]


class OneDeliveryPerFollowerTests(TransactionTestCase):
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

    def make_follower(self, name):
        FediFollower = self.old_apps.get_model("fedi", "FediFollower")
        return FediFollower.objects.create(
            actor=self.actor,
            remote_actor_id=f"https://remote.example/users/{name}",
            inbox=f"https://remote.example/users/{name}/inbox",
            state="accepted",
        )

    def make_activity(self, number):
        FediActivity = self.old_apps.get_model("fedi", "FediActivity")
        ap_id = f"https://example.com/activities/{number}"
        return FediActivity.objects.create(
            actor=self.actor, ap_id=ap_id, type="Create", payload={"id": ap_id}
        )

    def make_delivery(self, activity, follower, status):
        FediDelivery = self.old_apps.get_model("fedi", "FediDelivery")
        return FediDelivery.objects.create(activity=activity, follower=follower, status=status)

    def test_the_row_that_says_the_peer_has_it_is_the_one_kept(self):
        # The shape an edit left: delivered once, then fanned out again, and the
        # second row never updated. The peer does have the post.
        activity = self.make_activity(1)
        follower = self.make_follower("bob")
        sent = self.make_delivery(activity, follower, "sent")
        self.make_delivery(activity, follower, "queued")

        apps = self.run_migration()
        FediDelivery = apps.get_model("fedi", "FediDelivery")

        self.assertEqual([row.pk for row in FediDelivery.objects.all()], [sent.pk])

    def test_with_nothing_delivered_the_newest_row_survives(self):
        activity = self.make_activity(1)
        follower = self.make_follower("bob")
        self.make_delivery(activity, follower, "failed")
        latest = self.make_delivery(activity, follower, "queued")

        apps = self.run_migration()
        FediDelivery = apps.get_model("fedi", "FediDelivery")

        self.assertEqual([row.pk for row in FediDelivery.objects.all()], [latest.pk])

    def test_the_same_activity_to_two_followers_is_two_deliveries_still(self):
        activity = self.make_activity(1)
        first = self.make_delivery(activity, self.make_follower("bob"), "sent")
        second = self.make_delivery(activity, self.make_follower("carol"), "queued")

        apps = self.run_migration()
        FediDelivery = apps.get_model("fedi", "FediDelivery")

        self.assertCountEqual(
            FediDelivery.objects.values_list("pk", flat=True), [first.pk, second.pk]
        )
