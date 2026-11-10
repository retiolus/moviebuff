"""Notes raised before a collection existed have to be told about it.

Every note this server builds names where its likes, its boosts and its answers
live. ``replies`` was added last, and a note is rewritten only when the entry
behind it changes — so what was already published says nothing about the
conversation under it, and reads elsewhere as a post nobody has ever answered.
"""

from io import StringIO
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase, override_settings

from fedi.models import FediActivity


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class RepairNoteCollectionsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user(username="alice", password="pwd")
        cls.actor = cls.user.fediactor

    def store(self, note: dict) -> FediActivity:
        activity_id = f"https://example.com/activities/{uuid4()}"
        return FediActivity.objects.create(
            actor=self.actor,
            ap_id=activity_id,
            type="Create",
            payload={"id": activity_id, "type": "Create", "object": note},
        )

    def old_note(self) -> tuple[FediActivity, str]:
        """A note as this server raised them before ``replies`` existed."""
        note_uuid = uuid4()
        note_id = f"https://example.com/notes/{note_uuid}"
        return (
            self.store(
                {
                    "id": note_id,
                    "type": "Note",
                    "attributedTo": self.actor.actor_id,
                    "content": "Watched something.",
                    "likes": {"id": f"{note_id}/likes", "type": "Collection"},
                    "shares": {"id": f"{note_id}/shares", "type": "Collection"},
                }
            ),
            note_id,
        )

    def note_of(self, activity: FediActivity) -> dict:
        activity.refresh_from_db()
        return activity.payload["object"]

    def test_a_note_that_never_named_its_answers_now_does(self):
        activity, note_id = self.old_note()

        call_command("repair_note_collections", stdout=StringIO())

        self.assertEqual(
            self.note_of(activity)["replies"],
            {"id": f"{note_id}/replies", "type": "Collection"},
        )

    def test_what_it_already_named_is_left_exactly_as_it_was(self):
        # An address once published is one a peer may have followed.
        activity, note_id = self.old_note()
        before = self.note_of(activity)["likes"]

        call_command("repair_note_collections", stdout=StringIO())

        self.assertEqual(self.note_of(activity)["likes"], before)

    def test_a_note_that_names_all_three_is_not_rewritten(self):
        self.store(
            {
                "id": "https://example.com/notes/" + str(uuid4()),
                "type": "Note",
                "likes": {"id": "https://example.com/l", "type": "Collection"},
                "shares": {"id": "https://example.com/s", "type": "Collection"},
                "replies": {"id": "https://example.com/r", "type": "Collection"},
            }
        )
        out = StringIO()

        call_command("repair_note_collections", stdout=out)

        self.assertIn("Nothing to repair", out.getvalue())

    def test_a_note_published_somewhere_else_is_not_ours_to_repair(self):
        activity = self.store(
            {
                "id": "https://peer.example/notes/1",
                "type": "Note",
                "content": "Somebody else's post.",
            }
        )

        call_command("repair_note_collections", stdout=StringIO())

        self.assertNotIn("replies", self.note_of(activity))

    def test_a_dry_run_says_what_is_missing_and_writes_nothing(self):
        activity, _ = self.old_note()
        out = StringIO()

        call_command("repair_note_collections", "--dry-run", stdout=out)

        self.assertIn("1 notes would be repaired", out.getvalue())
        self.assertNotIn("replies", self.note_of(activity))

    def test_running_it_again_finds_nothing_left_to_do(self):
        self.old_note()
        call_command("repair_note_collections", stdout=StringIO())
        out = StringIO()

        call_command("repair_note_collections", stdout=out)

        self.assertIn("Nothing to repair", out.getvalue())
