"""What ``fedi.0042`` keeps when an account followed a target more than once.

It deletes rows, and it runs once against a database nobody can inspect
afterwards. What it must not lose is the id of the Follow the peer answered:
without it an unfollow has nothing to undo (ActivityPub §6.10) and the peer goes
on sending posts to somebody who left.
"""

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase

BEFORE = [("fedi", "0042_one_delivery_per_follower")]
AFTER = [("fedi", "0043_one_following_per_target")]


class OneFollowingPerTargetTests(TransactionTestCase):
    def setUp(self):
        executor = MigrationExecutor(connection)
        executor.migrate(BEFORE)
        executor.loader.build_graph()
        self.old_apps = executor.loader.project_state(BEFORE).apps
        self.actor = self.make_actor()
        self.target = "https://remote.example/users/bob"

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

    def make_following(self, state, follow_ap_id="", target=None):
        FediFollowing = self.old_apps.get_model("fedi", "FediFollowing")
        return FediFollowing.objects.create(
            actor=self.actor,
            remote_actor_id=target or self.target,
            state=state,
            follow_ap_id=follow_ap_id,
        )

    def test_the_request_the_peer_answered_is_the_one_kept(self):
        answered = self.make_following("accepted", "https://example.com/users/ana/follows/1")
        self.make_following("pending", "https://example.com/users/ana/follows/2")

        apps = self.run_migration()
        FediFollowing = apps.get_model("fedi", "FediFollowing")

        self.assertEqual([row.pk for row in FediFollowing.objects.all()], [answered.pk])

    def test_a_kept_row_with_no_follow_id_inherits_one(self):
        # Nothing could be undone otherwise: the peer only knows the request it
        # was sent, and the row that named it is the one going away.
        kept = self.make_following("accepted")
        self.make_following("pending", "https://example.com/users/ana/follows/2")

        apps = self.run_migration()
        FediFollowing = apps.get_model("fedi", "FediFollowing")
        survivor = FediFollowing.objects.get()

        self.assertEqual(survivor.pk, kept.pk)
        self.assertEqual(survivor.follow_ap_id, "https://example.com/users/ana/follows/2")

    def test_with_nothing_answered_the_row_that_sent_a_follow_survives(self):
        self.make_following("pending")
        sent = self.make_following("pending", "https://example.com/users/ana/follows/2")

        apps = self.run_migration()
        FediFollowing = apps.get_model("fedi", "FediFollowing")

        self.assertEqual([row.pk for row in FediFollowing.objects.all()], [sent.pk])

    def test_two_targets_are_two_rows_still(self):
        first = self.make_following("accepted", "https://example.com/users/ana/follows/1")
        second = self.make_following(
            "accepted",
            "https://example.com/users/ana/follows/2",
            target="https://remote.example/users/carol",
        )

        apps = self.run_migration()
        FediFollowing = apps.get_model("fedi", "FediFollowing")

        self.assertCountEqual(
            FediFollowing.objects.values_list("pk", flat=True), [first.pk, second.pk]
        )
