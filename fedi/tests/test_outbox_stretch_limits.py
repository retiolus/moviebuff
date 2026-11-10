"""What stops a stretch of an outbox, and that it loses nothing by being stopped."""

import json
import time
from types import SimpleNamespace
from unittest.mock import patch

from django.core.cache import cache
from django.test import TestCase, override_settings, tag

from fedi.models import FediRemoteActivity, FediRemoteActor, FediRemoteReview
from fedi.services.host_budget import HOLD_SECONDS, HostBudget
from fedi.services.remote_sync import (
    AFTER_A_LONG_STRETCH_SECONDS,
    CATCHUP_MAX_PAGES,
    HELD_ENTRIES_PER_SITE,
    HISTORY_MAX_PAGES,
    STRETCH_SECONDS,
    record_remote_activity,
    sync_remote_actor,
)
from fedi.tasks import MAX_SYNC_CHAIN, OUTBOX_STRETCH_TIME_LIMIT, sync_remote_actor_task
from fedi.tests.fakes import resolving_publicly, streamed_answer

AP = "https://www.w3.org/ns/activitystreams#Public"
HOST = "hers.example"
ACTOR_ID = f"https://{HOST}/users/her"
OUTBOX = f"{ACTOR_ID}/outbox"
ACTOR_DOC = {
    "id": ACTOR_ID,
    "type": "Person",
    "preferredUsername": "her",
    "inbox": f"{ACTOR_ID}/inbox",
    "outbox": OUTBOX,
}


def note(n, *, document=None):
    return {
        "id": f"https://{HOST}/notes/{n}",
        "type": "Note",
        "attributedTo": ACTOR_ID,
        "to": [AP],
        "tag": [{"type": "Movie", "href": document or f"https://{HOST}/movie/{n}", "name": "It"}],
        "rating": 4.0,
    }


def film_at(url):
    number = int(url.rsplit("/", 1)[-1]) + 1000
    return {
        "id": url,
        "type": "Movie",
        "external_resources": [{"url": f"https://www.themoviedb.org/movie/{number}"}],
    }


def dialled(status=200):
    """What a host answers: ``status``, or for a 200 the film at the address asked."""

    def get(url, _addresses, **_kwargs):
        answer = streamed_answer(json.dumps(film_at(url)).encode() if status == 200 else b"{}")
        answer.status_code = status
        return answer

    return get


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class OutboxStretchTestCase(TestCase):
    def setUp(self):
        cache.clear()
        for patcher in (
            resolving_publicly(),
            patch("fedi.services.remote_sync.fetch_actor", return_value=ACTOR_DOC),
            patch("fedi.services.remote_sync.is_moviebuff_actor", return_value=True),
            patch("fedi.services.remote_sync.is_catalogue_actor", return_value=False),
            patch("fedi.services.movies.TMDbConnector"),
        ):
            mocked = patcher.start()
            self.addCleanup(patcher.stop)
        mocked.return_value.get_movie_details.side_effect = lambda number, **_k: {
            "id": number,
            "title": f"Film {number}",
        }
        queue = patch("fedi.tasks.queue_with_backoff")
        self.queue = queue.start()
        self.addCleanup(queue.stop)
        self.clock = 1000.0
        self.a_page_takes = 0
        clock = patch(
            "fedi.services.remote_sync.time", SimpleNamespace(monotonic=lambda: self.clock)
        )
        clock.start()
        self.addCleanup(clock.stop)

    def outbox(self, *pages):
        """Stand in for the walk: ``pages`` of notes, each page's address ``page=<n>``."""
        served = [
            (notes, f"{OUTBOX}?page={n + 2}" if n + 1 < len(pages) else "")
            for n, notes in enumerate(pages)
        ]

        def walk_from(_outbox, *, start_url="", max_pages, admit=None, **_kw):
            starts = [""] + [following for _notes, following in served]
            first = starts.index(start_url)
            for page in served[first : first + max_pages]:
                if admit is not None and not admit():
                    return
                self.clock += self.a_page_takes
                yield page

        return patch("fedi.services.remote_sync.collection_pages", side_effect=walk_from)

    def sync(self, *pages, get=None, budget=None):
        budget = budget or HostBudget(50, 300)
        with (
            self.outbox(*pages) as self.walk,
            patch("fedi.utils.dialling.get", side_effect=get or dialled()) as self.dial,
            patch("fedi.services.remote_sync.HOST_BUDGET", budget),
            patch("fedi.services.host_budget.HOST_BUDGET", budget),
            self.captureOnCommitCallbacks(execute=True),
        ):
            return sync_remote_actor(ACTOR_ID)

    @property
    def actor(self):
        return FediRemoteActor.objects.get(id=ACTOR_ID)


class ANoteNobodyCanWaitOnTests(OutboxStretchTestCase):
    def test_a_page_naming_a_failing_host_costs_one_read_and_the_sites_share(self):
        page = [note(n) for n in range(HELD_ENTRIES_PER_SITE + 5)]

        result = self.sync(page, [note(100)], get=dialled(503))

        self.assertEqual(self.dial.call_count, 1)
        self.assertEqual(self.queue.call_count, HELD_ENTRIES_PER_SITE)
        self.assertTrue(result["more"])
        self.assertEqual(result["retry_in"], 300)
        self.assertEqual(self.actor.outbox_cursor, "")
        self.assertFalse(self.actor.outbox_complete)

    def test_a_page_of_notes_reads_no_more_than_its_hosts_budget_holds(self):
        page = [note(n) for n in range(30)]

        result = self.sync(page, budget=HostBudget(10, 300))

        # The page itself took one of the ten.
        self.assertEqual(self.dial.call_count, 9)
        self.assertTrue(result["more"])
        self.assertFalse(self.actor.outbox_complete)

    def test_a_host_named_by_a_note_pays_for_its_reads_and_no_other_does(self):
        pages = [note(n, document=f"https://victim.example/movie/{n}") for n in range(30)]

        self.sync(pages, get=dialled(503))

        self.assertEqual(self.dial.call_count, 1)

    def test_reading_the_page_again_asks_nothing_about_the_notes_already_waited_on(self):
        page = [note(n) for n in range(5)]
        self.sync(page, get=dialled(503))
        self.queue.reset_mock()
        cache.delete(f"fedi:hb:held:{HOST}:443")

        self.sync(page, get=dialled(503))

        self.assertEqual(self.dial.call_count, 0)
        self.queue.assert_not_called()

    @tag("slow")
    def test_an_account_with_more_new_titles_than_a_budget_loses_none_of_them(self):
        pages = [[note(n + 30 * p) for n in range(30)] for p in range(3)]

        with patch("fedi.services.remote_sync.HELD_ENTRIES_PER_SITE", 0):
            for _hop in range(12):
                result = self.sync(*pages, budget=HostBudget(10, 300))
                cache.clear()
                if not result["more"]:
                    break

        self.assertEqual(FediRemoteReview.objects.count(), 90)
        self.assertTrue(self.actor.outbox_complete)

    def test_a_document_failing_for_good_does_not_stop_the_notes_after_it(self):
        broken = f"https://{HOST}/movie/0"

        def get(url, addresses, **kwargs):
            return dialled(503 if url == broken else 200)(url, addresses, **kwargs)

        pages = ([note(n) for n in range(4)], [note(4)])
        with patch("fedi.services.remote_sync.HELD_ENTRIES_PER_SITE", 1):
            self.sync(*pages, get=get)
            self.assertEqual(self.queue.call_count, 1)
            self.assertEqual(self.actor.outbox_cursor, "")
            with patch("time.time", return_value=time.time() + HOLD_SECONDS + 1):
                result = self.sync(*pages, get=get)

        self.assertEqual(self.dial.call_args_list[0].args[0], f"https://{HOST}/movie/1")
        self.assertEqual(FediRemoteReview.objects.count(), 4)
        self.assertNotIn("retry_in", result)
        self.assertTrue(self.actor.outbox_complete)

    def test_a_stretch_stopped_on_a_page_of_its_history_keeps_its_place(self):
        FediRemoteActor.objects.create(
            id=ACTOR_ID,
            username="her",
            host=HOST,
            is_moviebuff=True,
            outbox_cursor=f"{OUTBOX}?page=2",
        )
        pages = ([note(0)], [note(n) for n in range(1, 30)], [note(30)])

        result = self.sync(*pages, get=dialled(503))

        self.assertTrue(result["more"])
        self.assertEqual(self.actor.outbox_cursor, f"{OUTBOX}?page=2")
        self.assertFalse(self.actor.outbox_complete)

    def test_a_catch_up_stopped_on_a_page_reads_nothing_below_it(self):
        with patch("fedi.services.remote_sync.HELD_ENTRIES_PER_SITE", 0):
            result = self.sync([], [note(0)], [note(1)], get=dialled(503))

        self.assertEqual(self.walk.call_count, 1)
        self.assertTrue(result["more"])
        self.assertEqual(self.actor.outbox_cursor, f"{OUTBOX}?page=2")

    def test_an_account_read_to_its_end_is_not_when_its_top_page_stopped_a_catch_up(self):
        FediRemoteActor.objects.create(
            id=ACTOR_ID, username="her", host=HOST, is_moviebuff=True, outbox_complete=True
        )

        with patch("fedi.services.remote_sync.HELD_ENTRIES_PER_SITE", 0):
            self.sync([note(0)], [note(1)], get=dialled(503))

        self.assertFalse(self.actor.outbox_complete)
        self.assertEqual(self.actor.outbox_cursor, "")

    def test_a_note_that_could_wait_on_a_chain_moves_the_walk_on(self):
        pages = ([note(0)], [note(1)])

        result = self.sync(*pages, get=dialled(503))

        self.assertEqual(self.queue.call_count, 2)
        self.assertFalse(result["more"])
        self.assertTrue(self.actor.outbox_complete)

    def test_a_page_holds_at_most_so_many_notes_for_this_server(self):
        with patch("fedi.services.remote_sync.PAGE_NOTES_MAX", 5):
            self.sync([note(n) for n in range(8)])

        self.assertEqual(FediRemoteActivity.objects.count(), 5)


class AStretchPastItsDeadlineTests(OutboxStretchTestCase):
    PAGES = ([note(0)], [note(1)], [note(2)], [note(3)])

    def setUp(self):
        super().setUp()
        # The time goes on filing, a TMDB timing out, say: no host's answer took it.
        charged = patch.object(HostBudget, "charge")
        charged.start()
        self.addCleanup(charged.stop)

    def test_it_stops_between_two_pages_and_says_there_is_more(self):
        self.a_page_takes = STRETCH_SECONDS / 2

        result = self.sync(*self.PAGES)

        self.assertTrue(result["more"])
        self.assertEqual(result["retry_in"], AFTER_A_LONG_STRETCH_SECONDS)
        self.assertEqual(FediRemoteActivity.objects.count(), 2)
        self.assertEqual(self.actor.outbox_cursor, f"{OUTBOX}?page=3")
        self.assertFalse(self.actor.outbox_complete)

    def test_the_time_is_for_the_whole_run_not_each_part_of_it(self):
        self.a_page_takes = STRETCH_SECONDS
        FediRemoteActor.objects.create(
            id=ACTOR_ID,
            username="her",
            host=HOST,
            is_moviebuff=True,
            outbox_cursor=f"{OUTBOX}?page=3",
        )

        result = self.sync(*self.PAGES)

        self.assertEqual(self.walk.call_count, 1)
        self.assertTrue(result["more"])
        self.assertEqual(self.actor.outbox_cursor, f"{OUTBOX}?page=2")

    def test_out_of_time_during_its_history_it_keeps_its_place_there(self):
        self.a_page_takes = STRETCH_SECONDS / 3
        known = [note(0)]
        self.sync(known, [note(1)])
        FediRemoteActor.objects.filter(id=ACTOR_ID).update(
            outbox_complete=False, outbox_cursor=f"{OUTBOX}?page=2"
        )
        self.clock = 1000.0

        result = self.sync(known, [note(1)], [note(2)], [note(3)], [note(4)])

        self.assertEqual(self.walk.call_count, 2)
        self.assertEqual(result["retry_in"], AFTER_A_LONG_STRETCH_SECONDS)
        self.assertEqual(self.actor.outbox_cursor, f"{OUTBOX}?page=4")

    def test_the_next_stretch_is_queued_and_delayed(self):
        self.a_page_takes = STRETCH_SECONDS

        with (
            patch.object(sync_remote_actor_task, "apply_async") as later,
            self.outbox(*self.PAGES),
            patch("fedi.utils.dialling.get", side_effect=dialled()),
        ):
            sync_remote_actor_task.apply(args=(ACTOR_ID, 3))

        later.assert_called_once_with(args=(ACTOR_ID, 4), countdown=AFTER_A_LONG_STRETCH_SECONDS)

    def test_the_last_page_read_past_the_deadline_leaves_nothing_more(self):
        self.a_page_takes = STRETCH_SECONDS

        result = self.sync([note(0)])

        self.assertFalse(result["more"])
        self.assertNotIn("retry_in", result)
        self.assertTrue(self.actor.outbox_complete)

    def test_an_account_read_to_its_end_is_reopened_by_a_catch_up_out_of_time(self):
        self.sync([note(0)], [note(1)])
        self.assertTrue(self.actor.outbox_complete)
        self.a_page_takes = STRETCH_SECONDS

        result = self.sync([note(7)], [note(0)], [note(1)])

        self.assertTrue(result["more"])
        self.assertEqual(self.actor.outbox_cursor, f"{OUTBOX}?page=2")
        self.assertFalse(self.actor.outbox_complete)

    def test_it_stops_itself_with_room_for_a_slow_page_before_the_kill(self):
        # One page's read (40 s) and ten notes on a TMDB timing out (13 s each).
        self.assertGreaterEqual(OUTBOX_STRETCH_TIME_LIMIT - STRETCH_SECONDS, 40 + 10 * 13)


class ASlowServerPaysForItsTimeTests(OutboxStretchTestCase):
    def setUp(self):
        super().setUp()
        self.a_page_takes = 13
        budget_clock = patch(
            "fedi.services.host_budget.time", SimpleNamespace(monotonic=lambda: self.clock)
        )
        budget_clock.start()
        self.addCleanup(budget_clock.stop)
        self.pages = [[note(n)] for n in range(200)]

    def test_a_stretch_ends_when_the_time_its_pages_took_has_spent_the_budget(self):
        result = self.sync(*self.pages)

        self.assertEqual(FediRemoteActivity.objects.count(), 5)
        self.assertTrue(result["more"])
        self.assertEqual(result["retry_in"], 300)

    @tag("slow")
    def test_a_chain_of_stretches_holds_a_worker_a_small_part_of_the_time(self):
        budget = HostBudget(50, 300)
        started = self.clock
        held = 0.0
        for _hop in range(MAX_SYNC_CHAIN + 1):
            before = self.clock
            result = self.sync(*self.pages, budget=budget)
            held += self.clock - before
            self.clock += result.get("retry_in", 0)

        self.assertLess(held, 60 * 60)
        self.assertLess(held / (self.clock - started), 0.2)

    def test_a_quick_server_is_not_stopped_by_the_clock(self):
        self.a_page_takes = 0.5

        result = self.sync(*self.pages[:10])

        self.assertEqual(FediRemoteActivity.objects.count(), 10)
        self.assertFalse(result["more"])

    def test_the_page_that_failed_after_a_long_wait_counts_too(self):
        budget = HostBudget(50, 300)

        def failing_at_the_end(_outbox, **_kwargs):
            yield [note(0)], ""
            self.clock += 40

        with (
            patch("fedi.services.remote_sync.collection_pages", side_effect=failing_at_the_end),
            patch("fedi.services.remote_sync.HOST_BUDGET", budget),
            patch("fedi.services.host_budget.HOST_BUDGET", budget),
            patch("fedi.utils.dialling.get", side_effect=dialled()),
        ):
            sync_remote_actor(ACTOR_ID)

        self.assertLess(budget.consume(HOST)[2], 12)


class ACatchUpPageWithAnAddressNoDatabaseTakesTests(OutboxStretchTestCase):
    def assert_it_costs_only_itself(self, odd):
        pages = [[note(0), {**note(1), "id": f"https://{HOST}/notes/{odd}"}, note(2)], [note(3)]]

        self.sync(*pages)

        self.assertEqual(FediRemoteActivity.objects.count(), 3)
        self.assertIsNotNone(self.actor.last_synced_at)
        self.assertTrue(self.actor.outbox_complete)

    def test_a_lone_surrogate_costs_only_that_note(self):
        self.assert_it_costs_only_itself("\ud800")

    def test_a_nul_costs_only_that_note(self):
        self.assert_it_costs_only_itself("\x00")

    def test_a_page_of_nothing_else_leaves_the_walk_going(self):
        pages = [[{**note(0), "id": f"https://{HOST}/notes/\ud800"}], [note(1)]]

        self.sync(*pages)

        self.assertIsNotNone(self.actor.last_synced_at)


class ACatchUpStoppedAboveAHistoryTests(OutboxStretchTestCase):
    """An account whose history is paused further down, with new pages on top of it."""

    def setUp(self):
        super().setUp()
        budget_clock = patch(
            "fedi.services.host_budget.time", SimpleNamespace(monotonic=lambda: self.clock)
        )
        budget_clock.start()
        self.addCleanup(budget_clock.stop)

    def an_account_paused_at(self, page):
        return FediRemoteActor.objects.create(
            id=ACTOR_ID,
            username="her",
            host=HOST,
            is_moviebuff=True,
            outbox_cursor=f"{OUTBOX}?page={page}",
        )

    def already_held(self, *notes):
        for held in notes:
            FediRemoteActivity.objects.create(
                remote_actor_id=ACTOR_ID,
                ap_id=held["id"],
                type="Create",
                payload={"id": held["id"], "type": "Create", "actor": ACTOR_ID, "object": held},
            )

    def sync_until_done(self, *pages, **kwargs):
        """Run the stretches a visit sets off, each when it asks to come back."""
        for _stretch in range(MAX_SYNC_CHAIN + 1):
            result = self.sync(*pages, **kwargs)
            if not result["more"]:
                return result
            self.clock += result.get("retry_in", 0)
        self.fail("still more to read after a whole chain of stretches")

    def rows_of(self, page):
        ids = [written["id"] for written in page]
        return FediRemoteActivity.objects.filter(ap_id__in=ids).count()

    @tag("slow")
    def test_stopped_on_its_budget_and_share_it_loses_none_of_the_pages_between(self):
        self.an_account_paused_at(3)
        pages = [[note(100 * p + n) for n in range(100)] for p in range(2)]
        pages.append([note(200 + n) for n in range(5)])

        first = self.sync(*pages)

        self.assertTrue(first["more"])
        self.assertEqual(self.rows_of(pages[0]), 100)
        self.assertEqual(self.rows_of(pages[1]), 0)
        self.assertFalse(self.actor.outbox_complete)

        self.clock += first["retry_in"]
        self.sync_until_done(*pages)

        self.assertEqual(self.rows_of(pages[1]), 100)
        self.assertEqual(self.rows_of(pages[2]), 5)
        self.assertTrue(self.actor.outbox_complete)

    def test_a_note_left_on_a_page_is_filed_and_the_page_under_it_is_read(self):
        self.an_account_paused_at(4)
        failing = {f"https://{HOST}/movie/2"}
        pages = [[note(n)] for n in range(4)]

        def get(url, addresses, **kwargs):
            return dialled(503 if url in failing else 200)(url, addresses, **kwargs)

        with patch("fedi.services.remote_sync.HELD_ENTRIES_PER_SITE", 0):
            first = self.sync(*pages, get=get)
            self.assertEqual(self.rows_of(pages[2]), 1)
            self.assertFalse(self.actor.outbox_complete)
            self.assertEqual(self.rows_of(pages[3]), 0)

            failing.clear()
            self.clock += first["retry_in"] + HOLD_SECONDS
            cache.clear()
            self.sync_until_done(*pages, get=get)

        self.assertEqual(FediRemoteActivity.objects.count(), 4)
        self.assertEqual(FediRemoteReview.objects.count(), 4)
        self.assertTrue(self.actor.outbox_complete)

    def test_refused_after_a_page_of_nothing_but_new_it_goes_on_from_there(self):
        self.an_account_paused_at(4)
        pages = [[note(n)] for n in range(4)]

        self.sync(*pages, budget=HostBudget(2, 300))

        self.assertEqual(self.actor.outbox_cursor, f"{OUTBOX}?page=2")
        self.assertFalse(self.actor.outbox_complete)

    def test_refused_on_a_page_holding_known_posts_it_keeps_its_place(self):
        self.an_account_paused_at(4)
        pages = [[note(0), note(1)], [note(2)], [note(3)], [note(4)]]
        self.already_held(note(1), note(2))

        self.sync(*pages, budget=HostBudget(2, 300))

        self.assertEqual(self.rows_of(pages[0]), 2)
        self.assertEqual(self.actor.outbox_cursor, f"{OUTBOX}?page=4")
        self.assertFalse(self.actor.outbox_complete)

    def test_out_of_time_on_a_page_holding_known_posts_it_keeps_its_place(self):
        self.an_account_paused_at(3)
        self.a_page_takes = STRETCH_SECONDS
        pages = [[note(0), note(1)], [note(2)], [note(3)]]
        self.already_held(note(1), note(2))

        self.sync(*pages)

        self.assertEqual(self.actor.outbox_cursor, f"{OUTBOX}?page=3")

    def test_a_catch_up_that_found_known_ground_goes_straight_to_the_history(self):
        self.an_account_paused_at(3)
        pages = [[note(0)], [note(1)], [note(2)]]
        self.already_held(note(0), note(1))

        self.sync(*pages)

        self.assertEqual(self.walk.call_args.kwargs["start_url"], f"{OUTBOX}?page=3")
        self.assertTrue(self.actor.outbox_complete)

    def test_more_new_pages_than_a_catch_up_reads_are_not_passed_over(self):
        self.an_account_paused_at(CATCHUP_MAX_PAGES + 2)
        pages = [[note(n)] for n in range(CATCHUP_MAX_PAGES + 2)]

        self.sync_until_done(*pages)

        self.assertEqual(FediRemoteActivity.objects.count(), CATCHUP_MAX_PAGES + 2)
        self.assertTrue(self.actor.outbox_complete)

    @tag("slow")
    def test_a_known_note_midway_down_the_page_stopped_on_loses_none_of_the_pages_between(self):
        self.an_account_paused_at(3)
        pages = [[note(100 * p + n) for n in range(100)] for p in range(2)]
        pages.append([note(200 + n) for n in range(5)])
        self.already_held(pages[0][50])

        first = self.sync(*pages)

        self.assertEqual(self.rows_of(pages[1]), 0)
        self.clock += first["retry_in"]
        self.sync_until_done(*pages)

        self.assertEqual([self.rows_of(page) for page in pages], [100, 100, 5])
        self.assertTrue(self.actor.outbox_complete)

    def test_a_note_delivered_on_top_of_a_page_stopped_on_loses_none_of_the_pages_between(self):
        def created(n):
            return {
                "id": f"https://{HOST}/notes/{n}/create",
                "type": "Create",
                "actor": ACTOR_ID,
                "object": note(n),
            }

        self.an_account_paused_at(3)
        pages = [[created(0), created(1)], [created(2), created(3)], [created(4)]]
        with patch("fedi.utils.dialling.get", side_effect=dialled()):
            record_remote_activity(ACTOR_ID, created(0))

        self.sync(*pages, budget=HostBudget(2, 300))

        self.assertEqual(self.rows_of(pages[1]), 0)
        self.assertEqual(self.actor.outbox_cursor, f"{OUTBOX}?page=2")

        self.sync_until_done(*pages, budget=HostBudget(100, 300))

        self.assertEqual([self.rows_of(page) for page in pages], [2, 2, 1])
        self.assertTrue(self.actor.outbox_complete)

    def test_a_run_killed_partway_down_a_page_loses_none_of_the_pages_between(self):
        class WorkerKilled(BaseException):
            pass

        self.an_account_paused_at(3)
        pages = [[note(n) for n in range(5)], [note(5), note(6)], [note(7)]]

        with (
            patch("fedi.services.remote_sync.written_by", side_effect=[True, True, WorkerKilled]),
            self.assertRaises(WorkerKilled),
        ):
            self.sync(*pages)

        self.assertEqual(self.rows_of(pages[0]), 2)
        self.assertEqual(self.actor.outbox_cursor, f"{OUTBOX}?page=3")

        self.a_page_takes = STRETCH_SECONDS
        self.sync(*pages)
        self.a_page_takes = 0

        self.assertEqual(self.rows_of(pages[1]), 0)
        self.sync_until_done(*pages)

        self.assertEqual([self.rows_of(page) for page in pages], [5, 2, 1])
        self.assertTrue(self.actor.outbox_complete)

    def left_on_a_page(self, pages, left):
        """Read ``pages``, ``left``'s document failing and the site's share spent, then not."""
        failing = {left["tag"][0]["href"]}

        def get(url, addresses, **kwargs):
            return dialled(503 if url in failing else 200)(url, addresses, **kwargs)

        with patch("fedi.services.remote_sync.HELD_ENTRIES_PER_SITE", 0):
            first = self.sync(*pages, get=get)
            kept_at = self.actor.outbox_cursor
            failing.clear()
            self.clock += first["retry_in"] + HOLD_SECONDS
            cache.clear()
            self.sync_until_done(*pages, get=get)
        return kept_at

    def test_a_note_left_on_a_page_ending_on_a_known_note_is_filed(self):
        self.an_account_paused_at(4)
        pages = [[note(0)], [note(1), note(2)], [note(3), note(4)], [note(5)]]
        self.already_held(note(2))

        kept_at = self.left_on_a_page(pages, note(1))

        self.assertEqual(kept_at, f"{OUTBOX}?page=2")
        self.assertTrue(FediRemoteReview.objects.filter(ap_id=note(1)["id"]).exists())
        self.assertEqual([self.rows_of(page) for page in pages], [1, 2, 2, 1])
        self.assertTrue(self.actor.outbox_complete)

    def test_a_note_left_on_the_top_page_gives_up_the_place_and_reads_the_history_again(self):
        self.an_account_paused_at(4)
        pages = [[note(0), note(1)], [note(2)], [note(3)], [note(4)]]
        self.already_held(note(1), note(2))

        kept_at = self.left_on_a_page(pages, note(0))

        self.assertEqual(kept_at, "")
        self.assertTrue(FediRemoteReview.objects.filter(ap_id=note(0)["id"]).exists())
        self.assertEqual([self.rows_of(page) for page in pages], [2, 1, 1, 1])
        self.assertTrue(self.actor.outbox_complete)

    def test_an_address_no_database_takes_is_not_the_last_note_asked_about(self):
        self.an_account_paused_at(4)
        odd = {**note(9), "id": f"https://{HOST}/notes/\ud800"}
        pages = [[note(0), note(1), odd], [note(2)], [note(3)], [note(4)]]
        self.already_held(note(1), note(2))

        self.sync(*pages, budget=HostBudget(2, 300))

        self.assertEqual(self.actor.outbox_cursor, f"{OUTBOX}?page=4")

    def pages_with_no_note_above(self, pages_of_notes):
        activity = {"id": "https://hers.example/removed", "type": "Remove"}
        return [[activity]] * CATCHUP_MAX_PAGES + [[note(n)] for n in range(pages_of_notes)]

    def test_pages_with_no_note_on_top_of_a_first_read_do_not_send_it_back_each_time(self):
        pages = self.pages_with_no_note_above(HISTORY_MAX_PAGES + 2)

        self.sync_until_done(*pages, budget=HostBudget(10_000, 300))

        self.assertEqual(FediRemoteActivity.objects.count(), HISTORY_MAX_PAGES + 2)
        self.assertTrue(self.actor.outbox_complete)

    def test_pages_with_no_note_on_top_leave_a_history_its_place(self):
        pages = self.pages_with_no_note_above(HISTORY_MAX_PAGES + 2)
        self.an_account_paused_at(CATCHUP_MAX_PAGES + 2)

        self.sync(*pages, budget=HostBudget(10_000, 300))

        self.assertEqual(
            self.walk.call_args.kwargs["start_url"], f"{OUTBOX}?page={CATCHUP_MAX_PAGES + 2}"
        )

    def test_new_notes_above_pages_with_no_note_still_take_the_place_over(self):
        pages = [[note(0)], *self.pages_with_no_note_above(0)[1:], [note(1)], [note(2)]]
        self.an_account_paused_at(CATCHUP_MAX_PAGES + 2)

        self.sync_until_done(*pages, budget=HostBudget(10_000, 300))

        self.assertEqual(FediRemoteActivity.objects.count(), 3)
        self.assertTrue(self.actor.outbox_complete)

    def test_a_stop_on_a_page_with_no_note_under_a_known_one_takes_the_place_over(self):
        activity = {"id": "https://hers.example/removed", "type": "Remove"}
        pages = [[note(0), note(1)], [activity], [note(2), note(3)], [note(4)]]
        self.an_account_paused_at(4)
        self.already_held(note(1))

        self.a_page_takes = STRETCH_SECONDS / 2
        self.sync(*pages, budget=HostBudget(10_000, 300))
        self.a_page_takes = 0

        self.assertEqual(self.actor.outbox_cursor, f"{OUTBOX}?page=3")
        self.sync_until_done(*pages)
        self.assertEqual([self.rows_of(page) for page in pages], [2, 0, 2, 1])
        self.assertTrue(self.actor.outbox_complete)

    def test_a_first_read_with_no_place_kept_is_read_through_as_it_was(self):
        pages = [[note(n)] for n in range(3)]

        self.sync_until_done(*pages)

        self.assertEqual(FediRemoteActivity.objects.count(), 3)
        self.assertTrue(self.actor.outbox_complete)
