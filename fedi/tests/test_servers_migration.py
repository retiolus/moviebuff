"""What ``fedi.0075`` records of the servers this one already knew."""

from datetime import datetime, timedelta

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase, override_settings, tag
from django.utils import timezone

from moviebuff.testing import put_the_schema_back

BEFORE = [("fedi", "0074_servers_and_block_options")]
AFTER = [("fedi", "0075_servers_already_known")]


@tag("slow")
@override_settings(ACTIVITYPUB_DOMAIN="https://example.com")
class ServersAlreadyKnownTests(TransactionTestCase):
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

    def test_each_server_held_is_recorded_once_dated_by_its_first_row(self):
        FediRemoteActor = self.old_apps.get_model("fedi", "FediRemoteActor")
        FediReply = self.old_apps.get_model("fedi", "FediReply")
        early = timezone.make_aware(datetime(2025, 1, 1))
        for n, when in enumerate((early, early + timedelta(days=30))):
            FediRemoteActor.objects.create(
                id=f"https://peer.example/users/u{n}",
                username=f"u{n}",
                host="peer.example",
                server="peer.example",
            )
            FediRemoteActor.objects.filter(id=f"https://peer.example/users/u{n}").update(
                created_at=when
            )
        FediReply.objects.create(
            ap_id="https://other.example/notes/1",
            author_actor_id="https://other.example/users/v",
            author_server="other.example",
            parent_note_id="https://example.com/notes/1",
            published=early,
            audience="public",
        )
        FediReply.objects.create(
            ap_id="https://example.com/notes/2",
            author_actor_id="https://example.com/users/ours",
            author_server="example.com",
            parent_note_id="https://peer.example/notes/9",
            published=early,
            audience="public",
        )

        apps = self.run_migration()

        FediServer = apps.get_model("fedi", "FediServer")
        self.assertEqual(
            sorted(FediServer.objects.values_list("host", flat=True)),
            ["other.example", "peer.example"],
        )
        self.assertEqual(FediServer.objects.get(host="peer.example").first_seen_at, early)
