"""Migration fedi.0068 counts a delivery that landed before ``FediReach`` existed."""

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase, tag

from moviebuff.testing import put_the_schema_back

BEFORE = [("fedi", "0067_reach_outlives_the_follower")]
AFTER = [("fedi", "0068_held_what_was_sent")]


@tag("slow")
class HeldWhatWasSentTests(TransactionTestCase):
    def setUp(self):
        executor = MigrationExecutor(connection)
        executor.migrate(BEFORE)
        executor.loader.build_graph()
        self.old_apps = executor.loader.project_state(BEFORE).apps

    def tearDown(self):
        put_the_schema_back()

    def run_migration(self):
        executor = MigrationExecutor(connection)
        executor.loader.build_graph()
        executor.migrate(AFTER)
        return executor.loader.project_state(AFTER).apps

    def test_a_server_a_send_landed_on_holds_the_activity_and_no_other_does(self):
        User = self.old_apps.get_model("auth", "User")
        FediActor = self.old_apps.get_model("fedi", "FediActor")
        FediActivity = self.old_apps.get_model("fedi", "FediActivity")
        FediFollower = self.old_apps.get_model("fedi", "FediFollower")
        FediDelivery = self.old_apps.get_model("fedi", "FediDelivery")
        FediReach = self.old_apps.get_model("fedi", "FediReach")
        actor = FediActor.objects.create(
            user=User.objects.create(username="alice"),
            actor_id="https://example.com/users/alice",
            inbox_url="https://example.com/users/alice/inbox",
            outbox_url="https://example.com/users/alice/outbox",
            followers_url="https://example.com/users/alice/followers",
            following_url="https://example.com/users/alice/following",
        )
        activity = FediActivity.objects.create(
            actor=actor,
            ap_id="https://example.com/activities/1",
            type="Create",
            payload={"type": "Create"},
        )
        for host, status in (
            ("sent.example", "sent"),
            ("Sent.example", "sent"),
            ("failed.example", "failed"),
            ("queued.example", "queued"),
        ):
            follower = FediFollower.objects.create(
                actor=actor,
                remote_actor_id=f"https://{host}/users/{status}{len(host)}",
                inbox=f"https://{host}/inbox",
                state="accepted",
            )
            FediDelivery.objects.create(activity=activity, follower=follower, status=status)
        FediReach.objects.create(activity=activity, server="sent.example")

        apps = self.run_migration()

        self.assertCountEqual(
            apps.get_model("fedi", "FediReach").objects.values_list("activity_id", "server"),
            [(activity.id, "sent.example")],
        )
