"""What ``fedi.0090`` does with answers filed under an answer of ours instead of its thread."""

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase, tag
from django.utils import timezone

from moviebuff.testing import put_the_schema_back

BEFORE = [("fedi", "0089_lists_and_recaps_are_about_a_title")]
AFTER = [("fedi", "0090_answers_to_our_answers_join_their_thread")]
ROOT = "https://example.com/notes/root"
OURS = "https://example.com/notes/ours"


@tag("slow")
class AnswersJoinTheirThreadTests(TransactionTestCase):
    def setUp(self):
        executor = MigrationExecutor(connection)
        executor.migrate(BEFORE)
        executor.loader.build_graph()
        self.old_apps = executor.loader.project_state(BEFORE).apps

    def tearDown(self):
        put_the_schema_back()

    def test_answers_to_our_answer_move_below_it_in_its_thread(self):
        FediReply = self.old_apps.get_model("fedi", "FediReply")

        def reply(ap_id, parent_note_id, depth, parent_reply=None):
            return FediReply.objects.create(
                ap_id=ap_id,
                parent_note_id=parent_note_id,
                parent_reply=parent_reply,
                parent_reply_ap_id=getattr(parent_reply, "ap_id", ""),
                depth=depth,
                author_actor_id="https://peer.example/users/a",
                published=timezone.now(),
            )

        theirs = reply("https://peer.example/notes/1", ROOT, 1)
        reply(OURS, ROOT, 2, theirs)
        first = reply("https://peer.example/notes/2", OURS, 1)
        reply("https://peer.example/notes/3", OURS, 2, first)

        executor = MigrationExecutor(connection)
        executor.loader.build_graph()
        executor.migrate(AFTER)
        FediReply = executor.loader.project_state(AFTER).apps.get_model("fedi", "FediReply")

        moved = FediReply.objects.filter(ap_id__startswith="https://peer.example/notes/")
        self.assertEqual(
            sorted(moved.values_list("ap_id", "parent_note_id", "parent_reply__ap_id", "depth")),
            [
                ("https://peer.example/notes/1", ROOT, None, 1),
                ("https://peer.example/notes/2", ROOT, OURS, 3),
                ("https://peer.example/notes/3", ROOT, "https://peer.example/notes/2", 4),
            ],
        )
