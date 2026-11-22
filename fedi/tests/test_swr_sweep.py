"""Marking something due is not reading it again."""

from unittest.mock import patch

from django.core.cache import cache
from django.test import TestCase
from django.utils import timezone

from fedi import swr, tasks
from fedi.models import FediRemoteState, FediReply
from fedi.services import refresher

ANSWER = "https://peer.example/users/bob/statuses/1"


class SweepTests(TestCase):
    def setUp(self):
        cache.clear()

    def an_answer(self, ap_id: str = ANSWER) -> FediRemoteState:
        """A reply this server holds and has never asked about a second time."""
        FediReply.objects.create(
            parent_note_id="https://example.com/notes/1",
            ap_id=ap_id,
            author_actor_id="https://peer.example/users/bob",
            content_html="<p>Still standing.</p>",
            published=timezone.now(),
        )
        return FediRemoteState.objects.create(
            ap_id=ap_id, kind=FediRemoteState.REPLY, host="peer.example"
        )

    def test_what_falls_due_is_actually_asked_about(self):
        state = self.an_answer()

        with patch.object(tasks, "_queue") as queue:
            swr.schedule_revalidation([(state.ap_id, FediRemoteState.REPLY)])

        state.refresh_from_db()
        self.assertIsNotNone(state.next_retry_at)
        queue.assert_called_once_with(tasks.refresh_due_remotes)

    def test_one_sweep_covers_everyone_who_looks(self):
        state = self.an_answer()
        other = self.an_answer("https://peer.example/users/bob/statuses/2")

        with patch.object(tasks, "_queue") as queue:
            swr.schedule_revalidation([(state.ap_id, FediRemoteState.REPLY)])
            swr.schedule_revalidation([(other.ap_id, FediRemoteState.REPLY)])

        self.assertEqual(queue.call_count, 1)

    def test_a_page_with_nothing_stale_asks_for_nothing(self):
        state = self.an_answer()
        state.last_success_at = timezone.now()
        state.stale_ttl_seconds = 3600
        state.save(update_fields=["last_success_at", "stale_ttl_seconds"])

        with patch.object(tasks, "_queue") as queue:
            swr.schedule_revalidation([(state.ap_id, FediRemoteState.REPLY)])

        queue.assert_not_called()

    def test_an_answer_its_author_took_down_stops_being_shown(self):
        state = self.an_answer()

        with patch.object(refresher, "_http_get_ap", return_value=(404, None, None)):
            swr.schedule_revalidation([(state.ap_id, FediRemoteState.REPLY)])

        self.assertIsNotNone(FediReply.objects.get(ap_id=ANSWER).deleted_at)
