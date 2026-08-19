"""Marking something due is not reading it again.

A page draws what it stored and, on the way, writes down that the remote things
it drew are worth asking about — see :mod:`fedi.swr`. Nothing read what was
written down: the scheduling ran on every visit, the sweep that acts on it was a
management command nobody ran, and a reply fetched once was a reply kept for
ever. An author taking their words back is announced with a ``Delete``, and a
``Delete`` is a delivery: it can be dropped by a peer, refused by a restart, or
never sent at all — and this server would go on showing what it had.
"""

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

        # Both are due; the sweep reads whatever is due, so one is enough
        # however many readers marked something.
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

        # The whole chain, as a visit runs it: the page marks the reply due, the
        # sweep it sets off reads it, finds it gone and takes it down here too.
        with patch.object(refresher, "_http_get_ap", return_value=(404, None, None)):
            swr.schedule_revalidation([(state.ap_id, FediRemoteState.REPLY)])

        self.assertIsNotNone(FediReply.objects.get(ap_id=ANSWER).deleted_at)
