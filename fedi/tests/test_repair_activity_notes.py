"""The repair path for a database whose activities name no note."""

from io import StringIO

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone

from fedi.models import FediActivity, FediRemoteActivity, FediRemoteActor


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class RepairingActivityNotesTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username="alice", password="pwd"
        )
        self.actor = self.user.fediactor
        self.note_id = "https://example.com/notes/one"
        FediActivity.objects.create(
            actor=self.actor,
            ap_id="https://example.com/activity/one",
            type="Create",
            payload={
                "type": "Create",
                "object": {"id": self.note_id, "type": "Note", "content": "Watched it"},
            },
            visibility="public",
        )
        peer = FediRemoteActor.objects.create(
            id="https://remote.example/actors/bob",
            username="bob",
            host="remote.example",
            last_synced_at=timezone.now(),
        )
        FediRemoteActivity.objects.create(
            remote_actor=peer,
            ap_id="https://remote.example/act/one",
            type="Create",
            payload={
                "type": "Create",
                "object": {
                    "id": "https://remote.example/note/one",
                    "type": "Note",
                    "content": "Added to watchlist",
                },
            },
        )

    def empty_the_columns(self):
        """The state a database is in when it took the columns without the fill."""
        FediActivity.objects.update(object_id="")
        FediRemoteActivity.objects.update(object_id="", action="")

    def run_command(self, *args):
        out = StringIO()
        call_command("repair_activity_notes", *args, stdout=out)
        return out.getvalue()

    def test_a_feed_gone_quiet_comes_back(self):
        self.empty_the_columns()
        self.assertNotContains(
            self.client.get("/users/alice?tab=activity"), "Watched it"
        )

        self.run_command()

        self.assertContains(self.client.get("/users/alice?tab=activity"), "Watched it")
        self.assertEqual(FediActivity.objects.get().object_id, self.note_id)
        self.assertEqual(FediRemoteActivity.objects.get().action, "watchlist")

    def test_it_says_what_it_found_and_writes_nothing_when_asked_not_to(self):
        self.empty_the_columns()

        said = self.run_command("--dry-run")

        self.assertIn("2 rows would be filled", said)
        self.assertEqual(FediActivity.objects.get().object_id, "")

    def test_running_it_on_a_healthy_database_does_nothing(self):
        said = self.run_command()

        self.assertIn("Nothing to repair", said)

    def test_an_activity_that_carries_no_note_is_left_alone(self):
        FediActivity.objects.create(
            actor=self.actor,
            ap_id="https://example.com/activity/accept",
            type="Accept",
            payload={"type": "Accept", "object": "https://remote.example/follows/1"},
        )
        FediActivity.objects.filter(type="Accept").update(object_id="")

        said = self.run_command()

        self.assertIn("Nothing to repair", said)
