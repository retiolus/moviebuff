"""A note waiting on a title costs one chain, and a site's notes a bounded number of them."""

import time
from unittest.mock import patch

import requests
from django.core.cache import cache
from django.test import TestCase, override_settings

from fedi.models import FediDomainBlock, FediRemoteActivity, FediRemoteActor
from fedi.services.domains import block_domain
from fedi.services.host_budget import HOST_BUDGET
from fedi.services.remote_sync import (
    HELD_ENTRIES_PER_SITE,
    HELD_ENTRY_SECONDS,
    _store,
    file_held_entry,
)
from fedi.tasks import file_held_entry_task
from fedi.tests.fakes import resolving_publicly, streamed_answer

AP = "https://www.w3.org/ns/activitystreams#Public"
HER = "https://hers.example/users/her"
OTHER = "https://other.example/users/other"
VICTIM = "https://victim.example/movie"
OWN = "https://hers.example/movie"


def failing(status=503):
    answer = streamed_answer(b"{}")
    answer.status_code = status
    return answer


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class HeldEntryChainTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.her = FediRemoteActor.objects.create(
            id=HER, username="her", host="hers.example", is_moviebuff=True
        )
        cls.other = FediRemoteActor.objects.create(
            id=OTHER, username="other", host="other.example", is_moviebuff=True
        )

    def setUp(self):
        for patcher in (
            resolving_publicly(),
            patch("fedi.utils.dialling.get", side_effect=lambda *_a, **_k: failing()),
            patch("fedi.tasks.queue_with_backoff"),
        ):
            started = patcher.start()
            self.addCleanup(patcher.stop)
        self.queue = started

    def note(self, n, *, actor=HER, document=OWN):
        host = actor.split("/users/")[0]
        return {
            "id": f"{host}/notes/{n}",
            "type": "Note",
            "attributedTo": actor,
            "to": [AP],
            "tag": [{"type": "Movie", "href": f"{document}/{n}", "name": "It"}],
            "rating": 4.0,
        }

    def store(self, count, *, sender=None, document=OWN, start=0):
        sender = sender or self.her
        with self.captureOnCommitCallbacks(execute=True):
            for n in range(start, start + count):
                note = self.note(n, actor=sender.id, document=document)
                _store(
                    sender,
                    f"{note['id']}/create",
                    {
                        "id": f"{note['id']}/create",
                        "type": "Create",
                        "actor": sender.id,
                        "object": note,
                    },
                )

    def test_a_page_of_notes_naming_a_failing_host_sets_off_at_most_the_sites_share(self):
        self.store(50)

        self.assertEqual(self.queue.call_count, HELD_ENTRIES_PER_SITE)
        self.assertEqual(FediRemoteActivity.objects.count(), 50)

    def test_reading_the_same_notes_again_sets_off_nothing_new(self):
        self.store(5)
        self.queue.reset_mock()

        self.store(5)

        self.queue.assert_not_called()

    def test_a_note_past_the_share_says_so_in_the_log(self):
        with self.assertLogs("fedi", level="INFO") as noted:
            self.store(HELD_ENTRIES_PER_SITE + 1)

        self.assertTrue(any("remote.entry.not_held" in line for line in noted.output))

    def test_a_note_past_the_share_can_still_get_a_chain_later(self):
        self.store(HELD_ENTRIES_PER_SITE + 1)
        self.queue.reset_mock()

        with patch("time.time", return_value=time.time() + HELD_ENTRY_SECONDS):
            self.store(1, start=HELD_ENTRIES_PER_SITE)

        self.queue.assert_called_once()

    def test_a_senders_share_is_its_own_whichever_site_it_names(self):
        self.store(HELD_ENTRIES_PER_SITE, document=VICTIM)
        self.queue.reset_mock()

        self.store(5, sender=self.other, document=VICTIM)

        self.assertEqual(self.queue.call_count, 5)

    def test_names_below_one_site_send_from_one_share(self):
        self.store(HELD_ENTRIES_PER_SITE)
        self.queue.reset_mock()
        below = FediRemoteActor.objects.create(
            id="https://a.hers.example/users/below",
            username="below",
            host="a.hers.example",
            is_moviebuff=True,
        )

        self.store(5, sender=below)

        self.queue.assert_not_called()

    def test_a_sender_spreading_notes_over_hosts_has_one_share_all_the_same(self):
        with self.captureOnCommitCallbacks(execute=True):
            for n in range(HELD_ENTRIES_PER_SITE + 5):
                note = self.note(n, document=f"https://host{n}.example/movie")
                _store(
                    self.her,
                    f"{note['id']}/create",
                    {
                        "id": f"{note['id']}/create",
                        "type": "Create",
                        "actor": HER,
                        "object": note,
                    },
                )

        self.assertEqual(self.queue.call_count, HELD_ENTRIES_PER_SITE)

    def test_tmdb_failing_costs_the_sender_its_share_and_no_other_site(self):
        with (
            patch(
                "fedi.services.movies.fetch_ap_object",
                return_value={
                    "id": f"{OWN}/0",
                    "type": "Movie",
                    "external_resources": [{"url": "https://www.themoviedb.org/movie/1398"}],
                },
            ),
            patch("fedi.services.movies.TMDbConnector") as connector,
        ):
            connector.return_value.get_movie_details.side_effect = requests.ConnectionError("no")
            self.store(1)

        self.queue.assert_called_once()

    def test_a_chain_that_ended_lets_the_next_read_ask_again(self):
        self.store(1)
        self.queue.reset_mock()

        with patch("fedi.services.movies.fetch_ap_object", return_value=None):
            file_held_entry_task.apply(args=[HER, "https://hers.example/notes/0"])
        self.store(1)

        self.queue.assert_called_once()

    def test_a_chain_giving_up_lets_the_next_read_ask_again(self):
        self.store(1)
        self.queue.reset_mock()
        cache.delete("fedi:hb:held:hers.example:443")

        file_held_entry_task.apply(args=[HER, "https://hers.example/notes/0"])
        cache.delete("fedi:hb:held:hers.example:443")
        self.store(1)

        self.queue.assert_called_once()

    def test_a_chain_still_retrying_keeps_the_place(self):
        self.store(1)
        self.queue.reset_mock()

        with patch.object(file_held_entry_task, "retry", side_effect=RuntimeError("retried")):
            result = file_held_entry_task.apply(args=[HER, "https://hers.example/notes/0"])
        self.assertIsInstance(result.result, RuntimeError)
        self.store(1)

        self.queue.assert_not_called()

    def test_a_refused_read_is_one_more_wait_with_nothing_dialled(self):
        self.store(1)
        with patch("fedi.utils.dialling.get") as dial:
            with patch.object(file_held_entry_task, "retry", side_effect=RuntimeError("retried")):
                file_held_entry_task.apply(args=[HER, "https://hers.example/notes/0"])

        dial.assert_not_called()
        self.assertTrue(HOST_BUDGET.is_held("hers.example:443"))

    def test_a_suspended_sender_is_no_longer_worked_for(self):
        self.store(1)
        with self.captureOnCommitCallbacks(execute=True):
            block_domain(domain="hers.example", severity=FediDomainBlock.Severity.SUSPEND)

        with patch("fedi.services.movies.fetch_ap_object") as read:
            self.assertFalse(file_held_entry(HER, "https://hers.example/notes/0"))

        read.assert_not_called()
