"""Following an account has to bring its history with it, not just what is next."""

import json
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import RequestFactory, TestCase, override_settings
from django.utils import timezone

from fedi.models import FediFollowing, FediRemoteActivity, FediRemoteActor
from fedi.services.remote_sync import sync_is_due, sync_remote_actor
from fedi.tasks import process_inbox_activity
from fedi.tests.fakes import A_SIGNATURE
from fedi.views import inbox

ACTOR_ID = "https://remote.example/users/bob"
AP_CT = 'application/ld+json; profile="https://www.w3.org/ns/activitystreams"'


def note_activity(index, content="Watched a movie"):
    return {
        "id": f"https://remote.example/activities/{index}",
        "type": "Create",
        "actor": ACTOR_ID,
        "object": {
            "id": f"https://remote.example/notes/{index}",
            "type": "Note",
            "attributedTo": ACTOR_ID,
            "content": content,
        },
    }


ACTOR_DOC = {
    "id": ACTOR_ID,
    "type": "Person",
    "preferredUsername": "bob",
    "name": "Bobby",
    "summary": "<p>Watches movies</p>",
    "url": "https://remote.example/@bob",
    "outbox": "https://remote.example/users/bob/outbox",
    "icon": {"url": "https://remote.example/bob.png"},
}


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class OutboxBackfillTests(TestCase):
    def _sync(self, items, *, moviebuff=True, catalogue=False, actor=None):
        """Sync an actor whose whole outbox is one page holding ``items``."""
        return self._sync_pages(
            [(items, "")], moviebuff=moviebuff, catalogue=catalogue, actor=actor
        )

    def _sync_pages(self, pages, *, moviebuff=True, catalogue=False, actor=None, dies_after=None):
        """Sync an actor whose outbox walks ``[(items, next_url), ...]``.

        The walk is replayed from wherever it is asked to start, so a run that
        resumes at a cursor sees what a real outbox would hand it there.
        ``dies_after`` stops one stretch dead once it has served that many
        pages, which is what a worker killed mid-walk does to it.
        """

        def walk_from(_outbox, *, start_url="", max_pages, **_kw):
            starts = [""] + [following for _items, following in pages]
            try:
                first = starts.index(start_url)
            except ValueError:  # pragma: no cover - a cursor we never handed out
                return
            for served, page in enumerate(pages[first : first + max_pages]):
                if dies_after is not None and served >= dies_after:
                    raise RuntimeError("killed mid-walk")
                yield page

        with (
            patch("fedi.services.remote_sync.fetch_actor", return_value=actor or ACTOR_DOC),
            patch("fedi.services.remote_sync.is_moviebuff_actor", return_value=moviebuff),
            patch("fedi.services.remote_sync.is_catalogue_actor", return_value=catalogue),
            patch("fedi.services.remote_sync.collection_pages", side_effect=walk_from) as walk,
        ):
            result = sync_remote_actor(ACTOR_ID)
        return result, walk

    def test_it_stores_the_notes_it_finds(self):
        result, _ = self._sync([note_activity(1), note_activity(2)])

        self.assertEqual(result["stored"], 2)
        self.assertEqual(FediRemoteActivity.objects.count(), 2)
        remote_actor = FediRemoteActor.objects.get(id=ACTOR_ID)
        self.assertEqual(remote_actor.display_name, "Bobby")
        self.assertEqual(remote_actor.avatar_url, "https://remote.example/bob.png")
        self.assertIn("Watches movies", remote_actor.summary)
        self.assertTrue(remote_actor.is_moviebuff)
        self.assertIsNotNone(remote_actor.last_synced_at)

    def test_running_it_twice_does_not_duplicate(self):
        self._sync([note_activity(1)])
        result, _ = self._sync([note_activity(1)])

        self.assertEqual(result["stored"], 0)
        self.assertEqual(FediRemoteActivity.objects.count(), 1)

    def test_it_leaves_another_server_alone(self):
        result, walk = self._sync([note_activity(1)], moviebuff=False)

        walk.assert_not_called()
        self.assertFalse(result["read_outbox"])
        self.assertEqual(FediRemoteActivity.objects.count(), 0)
        # The profile is still worth keeping.
        self.assertTrue(FediRemoteActor.objects.filter(id=ACTOR_ID).exists())

    def test_it_refuses_a_note_attributed_to_another_host(self):
        smuggled = note_activity(1)
        smuggled["id"] = "https://elsewhere.example/activities/1"
        result, _ = self._sync([smuggled])

        self.assertEqual(result["stored"], 0)
        self.assertEqual(FediRemoteActivity.objects.count(), 0)

    def test_it_skips_entries_that_are_not_notes(self):
        result, _ = self._sync(
            [
                {"id": "https://remote.example/activities/9", "type": "Like"},
                "https://remote.example/activities/10",
                note_activity(3),
            ]
        )
        self.assertEqual(result["stored"], 1)

    def test_it_reads_an_outbox_deeper_than_one_pass(self):
        # The bug this guards: the walk was capped at a few pages off the top and
        # started there every time, so an account that had logged more than that
        # — an imported list is hundreds — was never known past its newest few.
        pages = [([note_activity(i)], f"page={i + 1}") for i in range(6)]
        pages[-1] = (pages[-1][0], "")
        with (
            patch("fedi.services.remote_sync.CATCHUP_MAX_PAGES", 1),
            patch("fedi.services.remote_sync.HISTORY_MAX_PAGES", 5),
        ):
            result, _ = self._sync_pages(pages)

        self.assertEqual(result["stored"], 6)
        self.assertEqual(FediRemoteActivity.objects.count(), 6)
        actor = FediRemoteActor.objects.get(id=ACTOR_ID)
        self.assertTrue(actor.outbox_complete)
        self.assertFalse(result["more"])

    def test_a_later_run_carries_on_where_the_last_one_stopped(self):
        pages = [([note_activity(i)], f"page={i + 1}") for i in range(4)]
        pages[-1] = (pages[-1][0], "")
        budget = (
            patch("fedi.services.remote_sync.CATCHUP_MAX_PAGES", 1),
            patch("fedi.services.remote_sync.HISTORY_MAX_PAGES", 1),
        )
        with budget[0], budget[1]:
            first, _ = self._sync_pages(pages)
        self.assertTrue(first["more"])
        self.assertEqual(FediRemoteActivity.objects.count(), 2)
        actor = FediRemoteActor.objects.get(id=ACTOR_ID)
        self.assertEqual(actor.outbox_cursor, "page=2")
        self.assertFalse(actor.outbox_complete)

        # Reading it again picks up below the cursor rather than at the top.
        with budget[0], budget[1]:
            self._sync_pages(pages)
        with budget[0], budget[1]:
            self._sync_pages(pages)

        self.assertEqual(FediRemoteActivity.objects.count(), 4)
        actor.refresh_from_db()
        self.assertTrue(actor.outbox_complete)
        self.assertEqual(actor.outbox_cursor, "")

    def test_it_picks_up_what_an_account_posted_since(self):
        # No delivery ever reaches this server for an entry an import wrote, so
        # looking at the profile is the only thing that can find it.
        self._sync([note_activity(1)])
        result, _ = self._sync([note_activity(2), note_activity(1)])

        self.assertEqual(result["stored"], 1)
        self.assertEqual(FediRemoteActivity.objects.count(), 2)

    def test_a_caught_up_account_is_not_walked_to_the_bottom_again(self):
        pages = [([note_activity(i)], f"page={i + 1}") for i in range(3)]
        pages[-1] = (pages[-1][0], "")
        self._sync_pages(pages)
        self.assertTrue(FediRemoteActor.objects.get(id=ACTOR_ID).outbox_complete)

        _result, walk = self._sync_pages(pages)

        # One walk, off the top, abandoned at the first page holding nothing new.
        self.assertEqual(walk.call_count, 1)

    def test_a_second_import_on_the_peer_reopens_the_history(self):
        # An account read to the bottom is read off the top after that. If it
        # then imports another list, the top holds more than one pass can carry,
        # and what is under it has to be read again rather than declared known.
        first = [([note_activity(0)], "")]
        with patch("fedi.services.remote_sync.CATCHUP_MAX_PAGES", 1):
            self._sync_pages(first)
        self.assertTrue(FediRemoteActor.objects.get(id=ACTOR_ID).outbox_complete)

        # The import pushed two pages of new entries above the one already stored.
        grown = [
            ([note_activity(10)], "page=2"),
            ([note_activity(11)], "page=3"),
            ([note_activity(0)], ""),
        ]
        with (
            patch("fedi.services.remote_sync.CATCHUP_MAX_PAGES", 1),
            patch("fedi.services.remote_sync.HISTORY_MAX_PAGES", 5),
        ):
            result, _ = self._sync_pages(grown)

        self.assertEqual(result["stored"], 2)
        self.assertEqual(FediRemoteActivity.objects.count(), 3)
        self.assertTrue(FediRemoteActor.objects.get(id=ACTOR_ID).outbox_complete)

    def test_a_run_that_dies_halfway_is_not_one_that_finished(self):
        # The bug this guards: how far the walk got was written only once it had
        # got there, so a run killed partway left the account exactly as it
        # found it — complete — with the notes it had already stored in. The
        # next run's catch-up then met a top it knew, stopped at it, and the
        # stretch between the two was never read again.
        first = [([note_activity(0)], "")]
        with patch("fedi.services.remote_sync.CATCHUP_MAX_PAGES", 1):
            self._sync_pages(first)
        self.assertTrue(FediRemoteActor.objects.get(id=ACTOR_ID).outbox_complete)

        # An import writes three pages of entries above the one already stored.
        grown = [
            ([note_activity(10)], "page=2"),
            ([note_activity(11)], "page=3"),
            ([note_activity(12)], "page=4"),
            ([note_activity(0)], ""),
        ]
        budget = (
            patch("fedi.services.remote_sync.CATCHUP_MAX_PAGES", 1),
            patch("fedi.services.remote_sync.HISTORY_MAX_PAGES", 5),
        )
        with budget[0], budget[1], self.assertRaises(RuntimeError):
            self._sync_pages(grown, dies_after=1)

        actor = FediRemoteActor.objects.get(id=ACTOR_ID)
        self.assertFalse(actor.outbox_complete)
        self.assertEqual(actor.outbox_cursor, "page=3")

        # So the pages nobody read are read by the next run, not written off.
        with budget[0], budget[1]:
            self._sync_pages(grown)

        self.assertEqual(FediRemoteActivity.objects.count(), 4)
        actor.refresh_from_db()
        self.assertTrue(actor.outbox_complete)

    def test_a_page_it_cannot_fetch_does_not_count_as_the_end(self):
        pages = [([note_activity(1)], "page=2")]
        with (
            patch("fedi.services.remote_sync.CATCHUP_MAX_PAGES", 1),
            patch("fedi.services.remote_sync.HISTORY_MAX_PAGES", 5),
        ):
            # The walk from "page=2" yields nothing, as an unreachable page does.
            result, _ = self._sync_pages(pages)

        actor = FediRemoteActor.objects.get(id=ACTOR_ID)
        self.assertFalse(actor.outbox_complete)
        self.assertEqual(actor.outbox_cursor, "page=2")
        self.assertFalse(result["more"])

    def test_it_survives_an_unreachable_actor(self):
        with patch("fedi.services.remote_sync.fetch_actor", side_effect=OSError("boom")):
            result = sync_remote_actor(ACTOR_ID)
        self.assertEqual(result["stored"], 0)
        self.assertFalse(FediRemoteActor.objects.exists())


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class SyncScheduleTests(TestCase):
    def test_a_never_synced_moviebuff_actor_is_due(self):
        actor = FediRemoteActor.objects.create(
            id=ACTOR_ID, username="bob", host="remote.example", is_moviebuff=True
        )
        self.assertTrue(sync_is_due(actor))

    def test_a_freshly_synced_actor_is_not(self):
        actor = FediRemoteActor.objects.create(
            id=ACTOR_ID,
            username="bob",
            host="remote.example",
            is_moviebuff=True,
            last_synced_at=timezone.now(),
        )
        self.assertFalse(sync_is_due(actor))

    def test_another_servers_account_is_due_too(self):
        # Its posts are out of reach, but its name and its avatar are ours to
        # keep current, and nothing else on the site does it.
        actor = FediRemoteActor.objects.create(
            id=ACTOR_ID, username="bob", host="remote.example", is_moviebuff=False
        )
        self.assertTrue(sync_is_due(actor))

    def test_refreshing_an_account_with_no_outbox_to_read_still_counts(self):
        # Otherwise the clock never starts, and every page view asks for the
        # same refresh again.
        FediRemoteActor.objects.create(id=ACTOR_ID, username="bob", host="remote.example")
        with patch(
            "fedi.services.remote_sync.fetch_actor",
            return_value={"id": ACTOR_ID, "preferredUsername": "bob"},
        ):
            sync_remote_actor(ACTOR_ID)
        actor = FediRemoteActor.objects.get(id=ACTOR_ID)
        self.assertIsNotNone(actor.last_synced_at)
        self.assertFalse(sync_is_due(actor))


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class AcceptBackfillTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(username="alice", password="pwd")
        profile = self.user.userprofile
        profile.fedi_enabled = True
        profile.save()
        self.actor = self.user.fediactor

    def _deliver(self, activity):
        req = RequestFactory().post(
            "/users/alice/inbox",
            json.dumps(activity),
            content_type=AP_CT,
            HTTP_SIGNATURE=A_SIGNATURE,
        )
        with (
            patch("fedi.tasks.verify_http_signature") as verify,
            patch("fedi.views.process_inbox_activity.delay") as queued,
        ):
            verify.return_value = ({"id": ACTOR_ID}, f"{ACTOR_ID}#main-key")
            queued.side_effect = lambda rec_id: process_inbox_activity(rec_id)
            return inbox(req, "alice")

    def test_an_accept_triggers_the_backfill(self):
        FediFollowing.objects.create(
            actor=self.actor,
            remote_actor_id=ACTOR_ID,
            state=FediFollowing.PENDING,
            follow_ap_id="https://example.com/users/alice/follows/1",
        )

        with patch("fedi.tasks.sync_remote_actor_task.delay") as queued:
            self._deliver(
                {
                    "id": "https://remote.example/accepts/1",
                    "type": "Accept",
                    "actor": ACTOR_ID,
                    "object": "https://example.com/users/alice/follows/1",
                }
            )

        queued.assert_called_once_with(ACTOR_ID)
