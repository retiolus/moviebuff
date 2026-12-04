"""A peer's list's titles are read by a worker, on a schedule, within bounds."""

from datetime import timedelta
from unittest.mock import Mock, patch

import requests
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import DataError
from django.test import TestCase, override_settings
from django.utils import timezone

from fedi.list_cards import what_was_read
from fedi.models import (
    FediDomainBlock,
    FediFollowing,
    FediRemoteActivity,
    FediRemoteActor,
    FediRemoteList,
    ListItemUnmatched,
)
from fedi.services.domains import LIMIT, SUSPEND, block_domain, unblock_domain
from fedi.services.remote_list_reading import claim_due, read_remote_list
from fedi.services.remote_lists import (
    READ_DELAY,
    READ_LEASE,
    READ_SWEEP_PER_HOST,
    REMOTE_LIST_ITEM_TRIES,
    REMOTE_LIST_MAX_ITEMS,
    REMOTE_LIST_MAX_PAGES,
    REMOTE_LIST_READ_SECONDS,
    REMOTE_LIST_READ_TRIES,
    REMOTE_LIST_RESOLVE_PER_RUN,
    REMOTE_LIST_RETRY_S,
    absorb_list_note,
    forget_remote_list,
)
from fedi.tasks import read_peer_lists, read_remote_list_task
from fedi.tests.fakes import A_PUBLIC_ADDRESS
from fedi.tests.peer_lists import (
    BOB,
    CAROL,
    ITEMS_URL,
    LATER,
    LATEST,
    LIST_ID,
    Answer,
    item,
    list_post,
    note_url,
    page,
    work,
)
from movies.models import Movie, MovieAlias
from tv.models import TvSeason, TvShow

PAGE = "https://remote.example/lists/7/items?page={}"
READING = "fedi.services.remote_list_reading"


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class APeersListsTitlesAreReadTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        user = get_user_model().objects.create_user(username="alice", password="pwd")
        cls.actor = user.fediactor
        cls.bob = FediRemoteActor.objects.create(
            id=BOB, username="bob", host="remote.example", is_moviebuff=True
        )

    def setUp(self):
        judged = patch(
            "fedi.services.collections.checked_addresses", return_value=[A_PUBLIC_ADDRESS]
        )
        judged.start()
        self.addCleanup(judged.stop)
        self.asked = []
        self.answers = {}
        self.documents = {}

    def follow(self):
        FediFollowing.objects.create(
            actor=self.actor,
            remote_actor_id=BOB,
            state=FediFollowing.ACCEPTED,
            follow_ap_id="https://example.com/users/alice/follows/1",
        )

    def absorb(self, **post):
        post.setdefault("first", ITEMS_URL)
        row = absorb_list_note(self.bob, list_post(**post))
        self.assertIsInstance(row, FediRemoteList)
        return row

    def answer(self, url, **kwargs):
        """Return what the peer answers a GET of a page with; refused unless set."""
        found = self.answers.get(url)
        return found(**kwargs) if callable(found) else found or Answer(status=404)

    def get(self, url, *, signer=None, signed=True, **_kwargs):
        self.asked.append((url, signed, signer))
        return self.answer(url, signer=signer, signed=signed)

    def fetch(self, url, *, signer=None, **_kwargs):
        self.asked.append((url, "document", signer))
        found = self.documents.get(url)
        return found() if callable(found) else found

    def read(self, row, *, now=None, claim=None):
        with (
            patch("fedi.services.collections.signed_get", side_effect=self.get),
            patch(f"{READING}.fetch_ap_object", side_effect=self.fetch),
        ):
            return read_remote_list(row.pk, now=now or timezone.now(), claim=claim)

    def assertReadAfter(self, row, moment):
        """A read reschedules from when it ended, which a test's read is very near."""
        self.assertAlmostEqual(row.read_after, moment, delta=timedelta(seconds=5))

    def pages(self, *runs):
        """Serve ``runs`` of titles as pages 1, 2… each naming the next."""
        for number, titles in enumerate(runs, start=1):
            following = PAGE.format(number + 1) if number < len(runs) else ""
            self.answers[PAGE.format(number)] = Answer(page(titles, following=following))

    def titles(self, row):
        return list(row.items.values_list("work_url", flat=True))

    def pages_asked(self):
        return [url for url, how, _signer in self.asked if how != "document"]

    def serve_the_list(self, *, first=ITEMS_URL, author=BOB):
        """Have the list's own address answer with its document, naming ``first``."""
        self.documents[LIST_ID] = {
            "id": LIST_ID,
            "type": "Shelf",
            "attributedTo": author,
            "first": first,
        }

    def test_absorbing_schedules_a_read_a_minute_later_and_queues_nothing(self):
        before = timezone.now()

        with patch("fedi.tasks.read_remote_list_task.delay") as queued:
            row = self.absorb()

        row.refresh_from_db()
        self.assertGreaterEqual(row.read_after, before + timedelta(seconds=60))
        self.assertLessEqual(row.read_after, timezone.now() + timedelta(seconds=60))
        queued.assert_not_called()

    def test_a_burst_of_updates_is_read_once(self):
        first = self.absorb()
        first.refresh_from_db()
        for updated in (LATER, LATEST):
            self.absorb(verb="Update", updated=updated)

        row = FediRemoteList.objects.get()
        self.assertEqual(row.read_after, first.read_after)
        with patch("fedi.tasks._queue") as queued:
            with patch("fedi.tasks.timezone.now", return_value=row.read_after):
                self.assertEqual(read_peer_lists(), 1)
                self.assertEqual(read_peer_lists(), 0)
        self.assertEqual(queued.call_count, 1)

    def test_the_sweep_runs_on_a_clock_of_its_own(self):
        scheduled = settings.CELERY_BEAT_SCHEDULE["read-peer-lists"]

        self.assertEqual(scheduled["task"], read_peer_lists.name)
        self.assertLessEqual(scheduled["schedule"], 60)

    def test_the_sweep_claims_a_due_list_once_and_queues_its_read(self):
        row = self.absorb()
        now = timezone.now() + timedelta(minutes=2)

        with patch("fedi.tasks._queue") as queued:
            self.assertEqual(read_peer_lists(), 0, "not due for another minute")
        with (
            patch("fedi.tasks._queue") as queued,
            patch("fedi.tasks.timezone.now", return_value=now),
        ):
            self.assertEqual(read_peer_lists(), 1)
            self.assertEqual(read_peer_lists(), 0)

        queued.assert_called_once()
        self.assertEqual(queued.call_args.args[1], row.pk)
        row.refresh_from_db()
        self.assertEqual(row.read_after, now + READ_LEASE)

    def test_a_read_that_died_is_taken_up_again_after_its_hold(self):
        row = self.absorb()
        now = timezone.now() + timedelta(minutes=2)
        self.assertEqual(claim_due(now=now), [row.pk])

        with patch(f"{READING}._walk", side_effect=RuntimeError("worker killed")):
            with self.assertRaises(RuntimeError):
                self.read(row, now=now)

        self.assertEqual(claim_due(now=now + READ_LEASE - timedelta(seconds=1)), [])
        self.assertEqual(claim_due(now=now + READ_LEASE), [row.pk])

    def test_a_list_whose_read_message_was_lost_is_read_by_a_later_sweep(self):
        row = self.absorb()
        now = timezone.now() + timedelta(minutes=2)
        with (
            patch("fedi.tasks.read_remote_list_task.delay") as lost,
            patch("fedi.tasks.timezone.now", return_value=now),
        ):
            read_peer_lists()
        lost.assert_called_once_with(row.pk, (now + READ_LEASE).isoformat())
        self.pages([item(work(1))])

        with (
            patch("fedi.tasks.timezone.now", return_value=now + READ_LEASE),
            patch("fedi.services.collections.signed_get", side_effect=self.get),
            patch(f"{READING}.fetch_ap_object", side_effect=self.fetch),
        ):
            self.assertEqual(read_peer_lists(), 1)

        self.assertEqual(self.titles(row), [work(1)])

    def test_no_server_takes_more_than_its_share_of_a_sweep(self):
        dan = FediRemoteActor.objects.create(
            id="https://other.example/users/dan", username="dan", host="other.example"
        )
        now = timezone.now()

        def due(author, n, minutes_ago):
            return FediRemoteList.objects.create(
                remote_actor=author,
                note_id=f"{author.id}/notes/{n}",
                list_id=f"{author.id}/lists/{n}",
                href=f"{author.id}/lists/{n}",
                published=now,
                updated=now,
                read_after=now - timedelta(minutes=minutes_ago),
            ).pk

        crowd = [due(self.bob, n, 60 - n) for n in range(10)]
        late = due(dan, 1, 1)

        self.assertEqual(claim_due(now=now, limit=3), [*crowd[:READ_SWEEP_PER_HOST], late])

    def test_no_site_takes_more_than_its_share_of_a_sweep_whatever_its_hosts(self):
        now = timezone.now()
        crowd = []
        for n in range(10):
            author = FediRemoteActor.objects.create(
                id=f"https://s{n}.evil.example/users/eve",
                username="eve",
                host=f"s{n}.evil.example",
            )
            for m in range(3):
                crowd.append(
                    FediRemoteList.objects.create(
                        remote_actor=author,
                        note_id=f"{author.id}/notes/{m}",
                        list_id=f"{author.id}/lists/{m}",
                        href=f"{author.id}/lists/{m}",
                        published=now,
                        updated=now,
                        read_after=now - timedelta(minutes=120 - m),
                    ).pk
                )
        row = self.absorb()
        FediRemoteList.objects.filter(pk=row.pk).update(read_after=now - timedelta(minutes=5))

        claimed = claim_due(now=now)

        self.assertIn(row.pk, claimed)
        self.assertEqual(len(set(claimed) & set(crowd)), READ_SWEEP_PER_HOST)

    def test_no_site_takes_more_than_its_share_of_a_sweep_however_it_is_spelled(self):
        now = timezone.now()
        crowd = []
        for n in range(6):
            host = f"s{n}.bücher.example" if n % 2 else f"S{n}.XN--Bcher-kva.example."
            author = FediRemoteActor.objects.create(
                id=f"https://{host}/users/eve", username="eve", host=host
            )
            crowd.append(
                FediRemoteList.objects.create(
                    remote_actor=author,
                    note_id=f"{author.id}/notes/1",
                    list_id=f"{author.id}/lists/1",
                    href=f"{author.id}/lists/1",
                    published=now,
                    updated=now,
                    read_after=now - timedelta(minutes=120 - n),
                ).pk
            )

        self.assertEqual(claim_due(now=now), crowd[:READ_SWEEP_PER_HOST])

    def due_lists(self, hosts, *, now):
        """Have one list due on each of ``hosts``, the first the longest, and return them."""
        rows = []
        for n, host in enumerate(hosts):
            author, _created = FediRemoteActor.objects.get_or_create(
                id=f"https://{host}/users/eve", defaults={"username": "eve", "host": host}
            )
            rows.append(
                FediRemoteList.objects.create(
                    remote_actor=author,
                    note_id=f"{author.id}/notes/{n}",
                    list_id=f"{author.id}/lists/{n}",
                    href=f"{author.id}/lists/{n}",
                    published=now,
                    updated=now,
                    read_after=now - timedelta(minutes=120 - n),
                )
            )
        return rows

    def test_a_site_whose_reads_have_not_finished_gets_no_more_of_them(self):
        now = timezone.now()
        rows = self.due_lists(["evil.example"] * 10, now=now)

        sweeps = [claim_due(now=now + timedelta(minutes=m)) for m in range(6)]

        self.assertEqual(sweeps, [[rows[0].pk], [], [], [], [], []])

    def test_a_site_whose_reads_have_not_finished_keeps_nobody_elses_waiting(self):
        now = timezone.now()
        crowd = self.due_lists(["evil.example"] * 3, now=now)
        self.assertEqual(claim_due(now=now), [crowd[0].pk])
        late = self.due_lists(["good.example"], now=now)[0]

        self.assertEqual(claim_due(now=now + timedelta(minutes=1)), [late.pk])

    def test_a_sites_hosts_share_what_it_may_have_read_at_a_time(self):
        now = timezone.now()
        rows = self.due_lists([f"s{n}.evil.example" for n in range(4)], now=now)

        self.assertEqual(claim_due(now=now), [rows[0].pk])
        self.assertEqual(claim_due(now=now + timedelta(minutes=1)), [])

    def test_a_site_with_a_read_running_gets_no_other(self):
        now = timezone.now()
        rows = self.due_lists(["evil.example"] * 3, now=now)
        FediRemoteList.objects.filter(pk=rows[2].pk).update(
            read_after=now + READ_LEASE, read_held_until=now + READ_LEASE
        )

        self.assertEqual(claim_due(now=now), [])

    def test_a_read_set_for_later_is_no_read_running(self):
        now = timezone.now()
        rows = self.due_lists(["evil.example"] * 3, now=now)
        FediRemoteList.objects.filter(pk=rows[2].pk).update(
            read_after=now + timedelta(seconds=REMOTE_LIST_RETRY_S[1])
        )

        self.assertEqual(claim_due(now=now), [rows[0].pk])

    def test_a_read_that_ended_gives_its_site_its_turn_back(self):
        now = timezone.now()
        rows = self.due_lists(["evil.example"] * 3, now=now)
        claimed = claim_due(now=now)
        self.assertEqual(claim_due(now=now), [])

        self.read(rows[0], now=now, claim=now + READ_LEASE)

        rows[0].refresh_from_db()
        self.assertIsNone(rows[0].read_held_until)
        self.assertEqual(claim_due(now=now + timedelta(minutes=1)), [rows[1].pk])
        self.assertEqual(claimed, [rows[0].pk])

    def test_a_read_refused_as_suspended_gives_its_site_its_turn_back(self):
        row = self.absorb()
        now = timezone.now() + timedelta(minutes=2)
        claim_due(now=now)
        with self.captureOnCommitCallbacks(execute=True):
            block_domain(domain="remote.example", severity=SUSPEND)

        self.read(row, now=now, claim=now + READ_LEASE)

        row.refresh_from_db()
        self.assertIsNone(row.read_held_until)

    def test_a_site_whose_read_was_lost_gets_its_turn_back_when_the_hold_runs_out(self):
        now = timezone.now()
        rows = self.due_lists(["evil.example"] * 2, now=now)
        self.assertEqual(claim_due(now=now), [rows[0].pk])

        self.assertEqual(claim_due(now=now + READ_LEASE - timedelta(seconds=1)), [])
        self.assertEqual(claim_due(now=now + READ_LEASE), [rows[1].pk])
        self.assertEqual(claim_due(now=now + 2 * READ_LEASE), [rows[0].pk])

    def test_a_read_that_starts_late_holds_its_sites_turn_as_long_as_it_runs(self):
        row = self.absorb()
        claimed = timezone.now() + timedelta(minutes=2)
        self.assertEqual(claim_due(now=claimed), [row.pk])
        started = claimed + timedelta(minutes=9)
        seen = []

        def page_while_it_runs(**_kwargs):
            seen.append(FediRemoteList.objects.get(pk=row.pk).read_held_until)
            return Answer(page([item(work(1))]))

        self.answers[ITEMS_URL] = page_while_it_runs

        self.read(row, now=started, claim=claimed + READ_LEASE)

        self.assertEqual(seen, [started + READ_LEASE])

    def test_an_update_during_a_read_schedules_another(self):
        row = self.absorb()
        now = timezone.now()

        def page_then_an_update(**_kwargs):
            self.absorb(verb="Update", updated=LATER)
            return Answer(page([item(work(1))]))

        self.answers[ITEMS_URL] = page_then_an_update
        claim_due(now=now + timedelta(minutes=2))

        result = self.read(row, now=now)

        row.refresh_from_db()
        self.assertEqual(result.outcome, "overtaken")
        self.assertIsNone(row.items_updated)
        self.assertReadAfter(row, now + timedelta(seconds=60))

    def test_pages_are_walked_from_first_through_next_to_the_end(self):
        row = self.absorb()
        self.pages([item(work(1)), item(work(2))], [item(work(3))], [item(work(4), "last")])

        result = self.read(row)

        row.refresh_from_db()
        self.assertEqual(result.outcome, "read")
        self.assertEqual(self.pages_asked(), [PAGE.format(n) for n in (1, 2, 3)])
        self.assertEqual(self.titles(row), [work(n) for n in (1, 2, 3, 4)])
        self.assertEqual(row.items.get(position=3).note, "last")
        self.assertEqual((row.items_updated, row.items_tries), (row.updated, 0))

    def endless(self, per_page=1):
        """Serve pages that always name another, ``per_page`` new titles each."""

        def serve(url, **kwargs):
            number = int(url.rsplit("=", 1)[1])
            titles = [item(work(number * per_page + n)) for n in range(per_page)]
            return Answer(page(titles, following=PAGE.format(number + 1)))

        return serve

    def get_endless(self, per_page):
        serve = self.endless(per_page)

        def get(url, *, signer=None, signed=True, **_kwargs):
            self.asked.append((url, signed, signer))
            return serve(url)

        return get

    def read_endless(self, row, per_page=1):
        with (
            patch("fedi.services.collections.signed_get", side_effect=self.get_endless(per_page)),
            patch(f"{READING}.fetch_ap_object", side_effect=self.fetch),
            patch(f"{READING}.REMOTE_LIST_RESOLVE_PER_RUN", 0),
        ):
            return read_remote_list(row.pk, now=timezone.now())

    def test_a_walk_stops_at_its_page_cap(self):
        row = self.absorb()

        result = self.read_endless(row)

        self.assertEqual(result.outcome, "read")
        self.assertEqual(len(self.pages_asked()), REMOTE_LIST_MAX_PAGES)
        self.assertEqual(row.items.count(), REMOTE_LIST_MAX_PAGES)

    def test_a_walk_stopped_at_a_cap_says_so(self):
        row = self.absorb(totalItems=5000)

        self.read_endless(row)
        row.items.update(unmatched=ListItemUnmatched.OTHER)

        row.refresh_from_db()
        self.assertTrue(row.items_capped)
        self.assertTrue(what_was_read(row)["capped"])

    def test_a_list_walked_to_its_end_short_of_its_total_claims_no_cap(self):
        row = self.absorb(totalItems=3)
        self.pages([item(work(1)), item(work(2)), item("http://remote.example/movies/3")])

        with patch(f"{READING}.REMOTE_LIST_RESOLVE_PER_RUN", 0):
            self.assertEqual(self.read(row).outcome, "read")
        row.items.update(unmatched=ListItemUnmatched.OTHER)

        row.refresh_from_db()
        read = what_was_read(row)
        self.assertEqual((read["capped"], read["unreadable"]), (False, 1))

    def test_a_walk_stops_at_its_item_cap(self):
        row = self.absorb()

        result = self.read_endless(row, per_page=150)

        self.assertEqual(result.outcome, "read")
        self.assertEqual(len(self.pages_asked()), 7)
        self.assertEqual(row.items.count(), REMOTE_LIST_MAX_ITEMS)

    def test_a_walk_stops_at_its_deadline(self):
        row = self.absorb()
        ticks = iter([0.0, 30.0])

        with (
            patch("fedi.services.host_budget.HOST_BUDGET.consume", return_value=(True, 0.0, 9.0)),
            patch(f"{READING}.time", monotonic=lambda: next(ticks, 125.0)),
        ):
            result = self.read_endless(row)

        self.assertEqual(result.outcome, "read")
        self.assertEqual(len(self.pages_asked()), 2)
        self.assertEqual(row.items.count(), 2)

    def test_a_page_on_another_host_is_refused(self):
        row = self.absorb()
        self.answers[ITEMS_URL] = Answer(
            page([item(work(1))], following="https://elsewhere.example/lists/7/items?page=2")
        )

        result = self.read(row)

        row.refresh_from_db()
        self.assertEqual(result.outcome, "failed")
        self.assertEqual(self.pages_asked(), [ITEMS_URL])
        self.assertEqual((self.titles(row), row.items_tries), ([], 1))

    def test_a_page_that_is_not_activitystreams_or_too_large_is_refused(self):
        answers = {
            "html": Answer(page([item(work(1))]), content_type="text/html"),
            "too large": Answer(body=b'{"orderedItems": [' + b" " * (1024 * 1024) + b"]}"),
        }
        for case, answer in answers.items():
            with self.subTest(case):
                FediRemoteList.objects.all().delete()
                row = self.absorb()
                self.answers[ITEMS_URL] = answer

                result = self.read(row)

                self.assertEqual(result.outcome, "failed")
                self.assertEqual(self.titles(row), [])

    def test_a_failed_page_changes_nothing_and_is_tried_again_later(self):
        absorb_list_note(self.bob, list_post(items=[item(work(1))]))
        row = self.absorb(verb="Update", updated=LATER)
        self.answers[ITEMS_URL] = Answer(page([item(work(2))], following=PAGE.format(2)))
        self.answers[PAGE.format(2)] = Answer(status=500)
        now = timezone.now()

        result = self.read(row, now=now)

        row.refresh_from_db()
        self.assertEqual(result, ("failed", REMOTE_LIST_RETRY_S[0]))
        self.assertEqual((self.titles(row), row.items_tries), ([work(1)], 1))
        self.assertReadAfter(row, now + timedelta(seconds=REMOTE_LIST_RETRY_S[0]))

    def test_an_empty_collection_empties_the_list_and_is_no_failure(self):
        absorb_list_note(self.bob, list_post(items=[item(work(1))]))
        row = self.absorb(verb="Update", updated=LATER)
        self.answers[ITEMS_URL] = Answer(page([]))

        result = self.read(row)

        row.refresh_from_db()
        self.assertEqual(result.outcome, "read")
        self.assertEqual((self.titles(row), row.items_updated), ([], row.updated))
        self.assertIsNone(row.read_after)

    def test_a_title_whose_address_holds_a_control_character_is_dropped(self):
        row = self.absorb()
        self.pages([item(work(1) + "\u0000"), item(work(2))])

        result = self.read(row)

        self.assertEqual(result.outcome, "read")
        self.assertEqual(self.titles(row), [work(2)])

    def test_pages_the_database_refuses_count_as_a_failed_walk(self):
        row = self.absorb()
        self.pages([item(work(1))])

        with patch(f"{READING}.replace_items", side_effect=DataError("refused")):
            outcomes = [self.read(row).outcome for _ in range(REMOTE_LIST_READ_TRIES)]

        row.refresh_from_db()
        self.assertEqual(outcomes, ["failed", "failed", "gave_up"])
        self.assertEqual((row.items_tries, self.titles(row)), (REMOTE_LIST_READ_TRIES, []))

    def test_a_walk_failing_every_try_gives_up_and_says_so(self):
        row = self.absorb()

        outcomes = [self.read(row).outcome for _ in range(REMOTE_LIST_READ_TRIES)]

        row.refresh_from_db()
        self.assertEqual(outcomes, ["failed", "failed", "gave_up"])
        self.assertEqual(row.items_tries, REMOTE_LIST_READ_TRIES)
        self.assertIsNone(row.read_after)
        self.assertEqual(self.read(row).outcome, "read")
        self.assertEqual(len(self.pages_asked()), REMOTE_LIST_READ_TRIES)

    def test_a_list_that_gave_up_is_walked_again_at_its_next_change(self):
        row = self.absorb()
        for _ in range(REMOTE_LIST_READ_TRIES):
            self.read(row)
        row = self.absorb(verb="Update", updated=LATER)
        self.pages([item(work(1))])

        result = self.read(row)

        row.refresh_from_db()
        self.assertEqual(result.outcome, "read")
        self.assertEqual((self.titles(row), row.items_tries), ([work(1)], 0))

    def test_a_public_lists_pages_are_read_unsigned(self):
        row = self.absorb()
        self.pages([item(work(1))])

        self.read(row)

        self.assertEqual(
            [(signed, signer) for _url, signed, signer in self.asked[:1]], [(False, None)]
        )

    def test_a_public_list_refused_unsigned_is_never_read_as_a_member_who_follows(self):
        self.follow()
        row = self.absorb()
        self.serve_the_list()
        self.answers[ITEMS_URL] = lambda *, signed, **_kw: (
            Answer(page([item(work(1))])) if signed else Answer(status=404)
        )

        outcomes = [self.read(row).outcome for _ in range(REMOTE_LIST_READ_TRIES)]

        self.assertEqual(outcomes, ["failed", "failed", "gave_up"])
        self.assertEqual({(how, signer) for _url, how, signer in self.asked}, {(False, None)})
        self.assertEqual(self.titles(row), [])

    def test_a_followers_lists_pages_are_read_as_the_member_who_follows(self):
        self.follow()
        row = self.absorb(to=[f"{BOB}/followers"], cc=[])
        self.serve_the_list()
        self.pages([item(work(1))])

        self.read(row)

        self.assertEqual(
            [(how, signer) for _url, how, signer in self.asked[:2]],
            [("document", self.actor), (True, self.actor)],
        )
        self.assertEqual(self.titles(row), [work(1)])

    def test_a_signed_walk_starts_where_the_lists_own_document_says(self):
        carols = "https://remote.example/users/carol/shelf/complete/items?page=1"
        self.follow()
        row = self.absorb(to=[f"{BOB}/followers"], cc=[], first=carols)
        self.serve_the_list()
        self.pages([item(work(1))])

        self.read(row)

        self.assertEqual(self.pages_asked(), [ITEMS_URL])
        self.assertEqual(self.titles(row), [work(1)])

    def test_a_list_whose_document_is_somebody_elses_is_never_walked_signed(self):
        self.follow()
        row = self.absorb(to=[f"{BOB}/followers"], cc=[])
        self.serve_the_list(author=CAROL)
        self.pages([item(work(1))])

        result = self.read(row)

        row.refresh_from_db()
        self.assertEqual(result.outcome, "failed")
        self.assertEqual(self.pages_asked(), [])
        self.assertEqual((self.titles(row), row.items_tries), ([], 1))

    def test_a_followers_list_nobody_here_follows_is_not_walked(self):
        row = self.absorb(to=[f"{BOB}/followers"], cc=[])

        result = self.read(row)

        row.refresh_from_db()
        self.assertEqual(result.outcome, "nobody")
        self.assertEqual(self.asked, [])
        self.assertEqual(row.items_tries, REMOTE_LIST_READ_TRIES)
        self.assertIsNone(row.read_after)

    def test_a_list_taken_down_while_its_pages_are_read_is_let_go(self):
        row = self.absorb()

        def page_then_a_delete(**_kwargs):
            forget_remote_list(BOB, row.note_id)
            return Answer(page([item(work(1))]))

        self.answers[ITEMS_URL] = page_then_a_delete

        result = self.read(row)

        self.assertEqual(result, ("gone", None))
        self.assertFalse(FediRemoteList.objects.exists())

    def test_a_walk_for_an_older_envelope_does_not_overwrite_a_newer_one(self):
        row = self.absorb()

        def page_then_a_newer_list(**_kwargs):
            absorb_list_note(
                self.bob, list_post(verb="Update", updated=LATER, items=[item(work(9))])
            )
            return Answer(page([item(work(1))]))

        self.answers[ITEMS_URL] = page_then_a_newer_list

        result = self.read(row)

        row.refresh_from_db()
        self.assertEqual(result.outcome, "overtaken")
        self.assertEqual(self.titles(row), [work(9)])

    def test_a_spent_host_budget_pauses_the_walk_without_a_try(self):
        row = self.absorb()
        now = timezone.now()

        with patch(
            "fedi.services.host_budget.HOST_BUDGET.consume", return_value=(False, 12.3, 0.0)
        ):
            result = self.read(row, now=now)

        row.refresh_from_db()
        self.assertEqual(result, ("paused", 13))
        self.assertEqual((self.asked, row.items_tries), ([], 0))
        self.assertReadAfter(row, now + timedelta(seconds=13))

    def test_every_request_of_the_walk_is_charged_to_the_budget(self):
        row = self.absorb()
        self.answers[ITEMS_URL] = Answer({"type": "OrderedCollection", "first": PAGE.format(2)})
        self.answers[PAGE.format(2)] = Answer(page([item(work(1))]))

        with patch(
            "fedi.services.host_budget.HOST_BUDGET.consume",
            side_effect=[(True, 0.0, 0.0), (False, 30.0, 0.0)],
        ):
            result = self.read(row)

        self.assertEqual(result, ("paused", 30))
        self.assertEqual(self.pages_asked(), [ITEMS_URL])

    @override_settings(FEDI_HOST_BUDGET_TOKENS=1, FEDI_HOST_BUDGET_WINDOW=300)
    def test_the_walk_spends_the_budget_the_settings_give(self):
        row = self.absorb()
        self.pages([item(work(1))], [item(work(2))])

        result = self.read(row)

        self.assertEqual(result.outcome, "paused")
        self.assertEqual(self.pages_asked(), [PAGE.format(1)])

    def inline(self, *urls, **post):
        """Absorb a list holding ``urls`` inline, and return it."""
        row = absorb_list_note(self.bob, list_post(items=[item(url) for url in urls], **post))
        self.assertIsInstance(row, FediRemoteList)
        return row

    def carried(self, *urls):
        """Keep the post carrying the list :meth:`inline` holds, and an answer to it."""
        posted = list_post(items=[item(url) for url in urls])
        post = FediRemoteActivity.objects.create(
            remote_actor=self.bob, ap_id=posted["id"], type="Create", payload=posted
        )
        said = {"id": f"{note_url()}/answer", "type": "Note", "inReplyTo": note_url()}
        answer = FediRemoteActivity.objects.create(
            remote_actor=self.bob,
            ap_id=f"{said['id']}/create",
            type="Create",
            payload={"type": "Create", "object": said},
        )
        return post, answer

    def resolving(self, *, movie=None, show=None):
        return (
            patch(f"{READING}.movie_from_catalogue_object", return_value=movie),
            patch(f"{READING}.subject_from_catalogue_object", return_value=show),
        )

    def read_resolving(self, row, *, movie=None, show=None):
        films, series = self.resolving(movie=movie, show=show)
        with films, series:
            return self.read(row)

    def test_items_resolve_to_films_and_series_in_a_worker(self):
        movie = Movie.objects.create(tmdb_id=603, title="The Matrix")
        show = TvShow.objects.create(tmdb_id=1396, title="Breaking Bad")
        film, series = work(1), "https://remote.example/tv/2"
        self.documents = {
            film: {"id": film, "type": "Movie"},
            series: {"id": series, "type": "TVShow"},
        }
        row = self.inline(film, series)
        post, answer = self.carried(film, series)
        self.assertFalse(post.about_a_title)

        result = self.read_resolving(row, movie=movie, show=show)

        self.assertEqual(result.outcome, "read")
        self.assertEqual(
            list(row.items.values_list("movie", "show", "unmatched")),
            [(movie.pk, None, ""), (None, show.pk, "")],
        )
        row.refresh_from_db()
        self.assertIsNone(row.read_after)
        # Read, a list holding a film is about a title, and so is the conversation under it.
        for kept in (post, answer):
            kept.refresh_from_db()
            self.assertTrue(kept.about_a_title)

    def test_a_titles_document_pairs_no_other_servers_address_and_no_peer_title(self):
        held = Movie.objects.create(tmdb_id=238, title="The Godfather")
        elsewhere = "https://neodb.social/movie/the-godfather"
        self.documents = {
            work(1): {
                "id": work(1),
                "type": "Movie",
                "title": "Not the Godfather at all",
                "imdb": "tt99999999",
                "external_resources": [{"url": elsewhere}],
            }
        }
        row = self.inline(work(1))

        with patch("fedi.services.movies.TMDbConnector") as tmdb:
            tmdb.return_value.find_movie_by_imdb.return_value = None
            self.read(row)

        self.assertFalse(MovieAlias.objects.filter(url=elsewhere).exists())
        self.assertEqual(list(Movie.objects.all()), [held])
        self.assertEqual(row.items.get().unmatched, ListItemUnmatched.UNREADABLE)

    def test_tmdb_not_answering_for_a_titles_number_is_a_failed_try(self):
        self.documents = {work(1): {"id": work(1), "type": "Movie", "tmdb_id": 1398}}
        row = self.inline(work(1))

        with patch("fedi.services.movies.TMDbConnector") as tmdb:
            tmdb.return_value.get_movie_details.side_effect = [
                requests.ConnectionError("down"),
                {"id": 1398, "title": "Stalker"},
            ]
            self.read(row)
            first = row.items.values_list("movie", "unmatched", "tries").get()
            cache.clear()
            self.read(row)

        self.assertEqual(first, (None, "", 1))
        self.assertEqual(row.items.get().movie.title, "Stalker")

    def test_a_titles_number_tmdb_says_it_does_not_know_is_unreadable_at_once(self):
        self.documents = {work(1): {"id": work(1), "type": "Movie", "tmdb_id": 1398}}
        row = self.inline(work(1))
        missing = requests.Response()
        missing.status_code = 404

        with patch("fedi.services.movies.TMDbConnector") as tmdb:
            tmdb.return_value.get_movie_details.side_effect = requests.HTTPError(response=missing)
            self.read(row)

        found = row.items.values_list("unmatched", "tries").get()
        self.assertEqual(found, (ListItemUnmatched.UNREADABLE, 1))

    def test_a_season_a_book_or_a_record_is_left_out(self):
        show = TvShow.objects.create(tmdb_id=1396, title="Breaking Bad")
        season = TvSeason.objects.create(show=show, season_number=1)
        kinds = {"https://remote.example/tv/2/season/1": "TVSeason"}
        kinds.update({f"https://remote.example/{kind}/1": kind for kind in ("Edition", "Album")})
        self.documents = {url: {"id": url, "type": kind} for url, kind in kinds.items()}
        row = self.inline(*kinds)
        post, _answer = self.carried(*kinds)

        self.read_resolving(row, show=season)

        self.assertEqual(
            list(row.items.values_list("unmatched", flat=True)),
            [ListItemUnmatched.OTHER] * 3,
        )
        post.refresh_from_db()
        self.assertFalse(post.about_a_title)

    def test_a_season_known_here_is_left_out_without_asking(self):
        show = TvShow.objects.create(tmdb_id=1396, title="Breaking Bad")
        season = TvSeason.objects.create(show=show, season_number=1)
        row = self.inline(f"https://example.com/tv/show/{show.pk}/season/{season.season_number}")

        self.read_resolving(row)

        self.assertEqual(row.items.get().unmatched, ListItemUnmatched.OTHER)
        self.assertEqual(self.asked, [])

    def test_an_item_on_a_third_host_is_never_fetched(self):
        elsewhere = "https://elsewhere.example/movies/1"
        row = self.inline(elsewhere)

        self.read_resolving(row)

        self.assertEqual(row.items.get().unmatched, ListItemUnmatched.UNREADABLE)
        self.assertEqual(self.asked, [])

    def test_an_item_whose_document_names_another_address_is_not_trusted(self):
        movie = Movie.objects.create(tmdb_id=603, title="The Matrix")
        self.documents = {work(1): {"id": work(2), "type": "Movie"}}
        row = self.inline(work(1))

        result = self.read_resolving(row, movie=movie)

        found = row.items.get()
        self.assertEqual((found.movie, found.unmatched, found.tries), (None, "", 1))
        self.assertEqual(result.again_in, 60)

    def test_an_unreadable_item_is_tried_three_times_then_given_up(self):
        row = self.inline(work(1))

        for _ in range(3):
            cache.clear()
            self.read_resolving(row)

        found = row.items.get()
        self.assertEqual((found.unmatched, found.tries), (ListItemUnmatched.UNREADABLE, 3))
        row.refresh_from_db()
        self.assertIsNone(row.read_after)

    def test_title_look_ups_stop_when_the_host_budget_is_spent(self):
        row = self.inline(work(1), work(2))
        now = timezone.now()

        with patch(
            "fedi.services.host_budget.HOST_BUDGET.consume",
            side_effect=[(True, 0.0, 0.0), (False, 30.0, 0.0)],
        ):
            result = self.read(row, now=now)

        self.assertEqual([url for url, _how, _signer in self.asked], [work(1)])
        self.assertEqual(result.again_in, 30)
        self.assertEqual(row.items.get(work_url=work(2)).tries, 0)
        row.refresh_from_db()
        self.assertReadAfter(row, now + timedelta(seconds=30))

    def test_a_title_that_cannot_be_looked_up_holds_up_none_after_it(self):
        movie = Movie.objects.create(tmdb_id=603, title="The Matrix")
        self.documents = {url: {"id": url, "type": "Movie"} for url in (work(1), work(2))}
        row = self.inline(work(1), work(2))

        with patch(
            f"{READING}.movie_from_catalogue_object",
            side_effect=lambda data, **_kw: movie if data["id"] == work(2) else 1 / 0,
        ):
            for _ in range(REMOTE_LIST_ITEM_TRIES):
                self.read(row)

        self.assertEqual(
            list(row.items.values_list("movie", "unmatched", "tries")),
            [(None, ListItemUnmatched.UNREADABLE, 3), (movie.pk, "", 1)],
        )
        row.refresh_from_db()
        self.assertIsNone(row.read_after)

    def test_a_try_at_a_title_is_counted_before_it_is_made(self):
        class Stopped(BaseException):
            """What a worker stopped by its time limit leaves behind."""

        row = self.inline(work(1))
        self.documents = {work(1): Mock(side_effect=Stopped)}

        with self.assertRaises(Stopped):
            self.read(row)

        self.assertEqual(row.items.get().tries, 1)

    def test_look_ups_stop_at_their_deadline_and_carry_on_later(self):
        row = self.inline(work(1), work(2))
        ticks = iter([0.0, 30.0])

        with patch(f"{READING}.time", monotonic=lambda: next(ticks, 125.0)):
            result = self.read_resolving(row)

        self.assertEqual([url for url, _how, _signer in self.asked], [work(1)])
        self.assertEqual(result.again_in, 60)

    def titles_asked(self):
        return [url for url, how, _signer in self.asked if how == "document"]

    def test_a_walk_and_its_look_ups_share_one_deadline(self):
        row = self.absorb()
        self.pages([item(work(1)), item(work(2))])
        ticks = iter([0.0, 110.0])

        with patch(f"{READING}.time", monotonic=lambda: next(ticks, 121.0)):
            result = self.read_resolving(row)

        self.assertEqual(self.titles_asked(), [work(1)])
        self.assertEqual(result.again_in, 60)

    def test_a_walk_that_spent_a_reads_time_leaves_its_look_ups_to_the_next(self):
        row = self.absorb()
        self.pages([item(work(1))])
        ticks = iter([0.0])

        with patch(f"{READING}.time", monotonic=lambda: next(ticks, 121.0)):
            result = self.read_resolving(row)

        self.assertEqual(self.titles_asked(), [])
        self.assertEqual(self.titles(row), [work(1)])
        self.assertEqual(result.again_in, 60)

    def test_a_read_that_ran_long_is_not_due_again_as_it_ends(self):
        row = self.inline(work(1), work(2))
        now = timezone.now()
        ticks = iter([0.0, 30.0])

        with patch(f"{READING}.time", monotonic=lambda: next(ticks, 400.0)):
            films, series = self.resolving()
            with films, series:
                result = self.read(row, now=now)

        self.assertEqual(result.again_in, 60)
        row.refresh_from_db()
        self.assertEqual(row.read_after, now + timedelta(seconds=460))

    def test_a_read_is_stopped_past_the_last_page_its_deadline_lets_start(self):
        slowest_page = 40

        limit = read_remote_list_task.time_limit
        self.assertGreater(limit, REMOTE_LIST_READ_SECONDS + slowest_page)
        self.assertLess(limit, REMOTE_LIST_READ_SECONDS + 2 * slowest_page)
        self.assertLess(limit, READ_LEASE.total_seconds())

    def test_a_read_holds_its_list_from_when_it_starts(self):
        row = self.absorb()
        claimed = timezone.now() + timedelta(minutes=2)
        self.assertEqual(claim_due(now=claimed), [row.pk])
        started = claimed + timedelta(minutes=5)
        seen = []

        def page_while_the_first_hold_runs_out(**_kwargs):
            seen.append(claim_due(now=claimed + READ_LEASE + timedelta(seconds=1)))
            return Answer(page([item(work(1))]))

        self.answers[ITEMS_URL] = page_while_the_first_hold_runs_out

        self.read(row, now=started, claim=claimed + READ_LEASE)

        self.assertEqual(seen, [[]])
        self.assertEqual(self.titles(row), [work(1)])

    def test_a_read_whose_list_was_claimed_again_leaves_it_to_that_read(self):
        row = self.absorb()
        claimed = timezone.now() + timedelta(minutes=2)
        claim_due(now=claimed)
        self.assertEqual(claim_due(now=claimed + READ_LEASE), [row.pk])

        result = self.read(row, now=claimed + READ_LEASE, claim=claimed + READ_LEASE)

        self.assertEqual(result.outcome, "claimed_again")
        self.assertEqual(self.asked, [])

    def test_a_walk_its_worker_was_stopped_in_still_spends_a_try(self):
        class Stopped(BaseException):
            """What a worker stopped by its time limit leaves behind."""

        row = self.absorb()
        self.answers[ITEMS_URL] = Mock(side_effect=Stopped)

        for _ in range(REMOTE_LIST_READ_TRIES):
            with self.assertRaises(Stopped):
                self.read(row)
        result = self.read(row)

        row.refresh_from_db()
        self.assertEqual(result.outcome, "read")
        self.assertEqual(row.items_tries, REMOTE_LIST_READ_TRIES)
        self.assertEqual(len(self.pages_asked()), REMOTE_LIST_READ_TRIES)

    def test_a_title_its_worker_was_stopped_on_is_given_up_after_its_tries(self):
        class Stopped(BaseException):
            """What a worker stopped by its time limit leaves behind."""

        row = self.inline(work(1))
        self.documents = {work(1): Mock(side_effect=Stopped)}

        for _ in range(REMOTE_LIST_ITEM_TRIES):
            cache.clear()
            with self.assertRaises(Stopped):
                self.read(row)
        self.read(row)

        found = row.items.get()
        self.assertEqual((found.unmatched, found.tries), (ListItemUnmatched.UNREADABLE, 3))
        self.assertEqual(len(self.asked), REMOTE_LIST_ITEM_TRIES)

    def test_a_list_changed_during_a_look_up_is_walked_next(self):
        row = self.inline(work(1))
        now = timezone.now()

        def document_after_the_list_names_its_pages():
            absorb_list_note(self.bob, list_post(verb="Update", updated=LATER, first=ITEMS_URL))
            return {"id": work(1), "type": "Movie"}

        self.documents = {work(1): document_after_the_list_names_its_pages}
        movie = Movie.objects.create(tmdb_id=603, title="The Matrix")
        films, series = self.resolving(movie=movie)
        with films, series:
            result = self.read(row, now=now)

        row.refresh_from_db()
        self.assertEqual(result, ("read", None))
        self.assertReadAfter(row, now + timedelta(seconds=60))

    def test_a_look_up_survives_the_items_being_replaced_meanwhile(self):
        movie = Movie.objects.create(tmdb_id=603, title="The Matrix")
        row = self.inline(work(1))

        def document_after_a_newer_list():
            absorb_list_note(
                self.bob,
                list_post(verb="Update", updated=LATER, items=[item(work(5)), item(work(1))]),
            )
            return {"id": work(1), "type": "Movie"}

        self.documents = {work(1): document_after_a_newer_list}

        self.read_resolving(row, movie=movie)

        self.assertEqual(
            list(row.items.values_list("work_url", "movie")), [(work(5), None), (work(1), movie.pk)]
        )

    def test_resolution_is_bounded_per_run_and_carries_on(self):
        urls = [work(n) for n in range(REMOTE_LIST_RESOLVE_PER_RUN + 10)]
        row = self.inline(*urls)

        first = self.read_resolving(row)
        asked_first = len(self.asked)
        cache.clear()
        self.read_resolving(row)

        self.assertEqual(asked_first, REMOTE_LIST_RESOLVE_PER_RUN)
        self.assertEqual(first.again_in, 60)
        self.assertFalse(row.items.filter(tries=0).exists())

    def test_an_address_once_resolved_is_never_fetched_again(self):
        movie = Movie.objects.create(tmdb_id=603, title="The Matrix")
        self.documents = {
            work(1): {
                "id": work(1),
                "type": "Movie",
                "external_resources": [{"url": "https://www.themoviedb.org/movie/603"}],
            }
        }
        row = self.inline(work(1))
        with patch("fedi.services.movies.TMDbConnector") as tmdb:
            tmdb.return_value.get_movie_details.return_value = {}
            self.read(row)
        self.assertTrue(MovieAlias.objects.filter(url=work(1), movie=movie).exists())
        asked = len(self.asked)

        row = self.inline(work(1), verb="Update", updated=LATER)
        other = self.inline(work(1), index=2, list_id="https://remote.example/lists/8/")
        self.read_resolving(row)
        self.read_resolving(other)

        self.assertEqual(len(self.asked), asked)
        self.assertEqual(row.items.get().movie, movie)
        self.assertEqual(other.items.get().movie, movie)

    def test_a_title_deleted_here_returns_its_item_to_pending_and_it_is_looked_up_again(self):
        movie = Movie.objects.create(tmdb_id=603, title="The Matrix")
        self.documents = {work(1): {"id": work(1), "type": "Movie"}}
        row = self.inline(work(1))
        self.read_resolving(row, movie=movie)

        movie.delete()
        found = row.items.get()
        self.assertEqual((found.movie, found.unmatched), (None, ""))
        row.refresh_from_db()
        self.assertEqual(claim_due(now=timezone.now() + READ_DELAY), [row.pk])

        again = Movie.objects.create(tmdb_id=603, title="The Matrix")
        self.read_resolving(row, movie=again)

        self.assertEqual(row.items.get().movie, again)

    def a_list_with_nothing_owed(self):
        movie = Movie.objects.create(tmdb_id=603, title="The Matrix")
        self.documents = {work(9): {"id": work(9), "type": "Movie"}}
        row = self.inline(work(9), index=9, list_id="https://remote.example/lists/9/")
        self.read_resolving(row, movie=movie)
        row.refresh_from_db()
        self.assertIsNone(row.read_after)
        return row

    def test_limiting_a_server_never_suspended_reads_none_of_its_lists_again(self):
        done = self.a_list_with_nothing_owed()

        for reason in ("spam", "spam, and rude"):
            with self.captureOnCommitCallbacks(execute=True):
                block_domain(domain="remote.example", severity=LIMIT, reason=reason)

            done.refresh_from_db()
            self.assertIsNone(done.read_after)

    def test_lifting_a_limit_reads_none_of_its_lists_again(self):
        done = self.a_list_with_nothing_owed()
        with self.captureOnCommitCallbacks(execute=True):
            block_domain(domain="remote.example", severity=LIMIT)

        with self.captureOnCommitCallbacks(execute=True):
            unblock_domain("remote.example")

        done.refresh_from_db()
        self.assertIsNone(done.read_after)

    def test_a_list_read_while_its_server_was_suspended_is_read_once_it_is_not(self):
        done = self.a_list_with_nothing_owed()
        row = self.inline(work(1))
        with self.captureOnCommitCallbacks(execute=True):
            block_domain(domain="remote.example", severity=SUSPEND)
        self.assertEqual(self.read(row).outcome, "suspended")
        row.refresh_from_db()
        self.assertIsNone(row.read_after)

        with self.captureOnCommitCallbacks(execute=True):
            unblock_domain("remote.example")

        self.assertEqual(claim_due(now=timezone.now() + READ_DELAY), [row.pk])
        done.refresh_from_db()
        self.assertIsNone(done.read_after)

    def a_list_on_a_subdomain(self):
        host = "s1.remote.example"
        author = FediRemoteActor.objects.create(
            id=f"https://{host}/users/eve", username="eve", host=host
        )
        return FediRemoteList.objects.create(
            remote_actor=author,
            note_id=f"{author.id}/notes/1",
            list_id=f"{author.id}/lists/1",
            href=f"{author.id}/lists/1",
            items_url=f"{author.id}/lists/1/items",
            published=timezone.now(),
            updated=timezone.now(),
        )

    def test_limiting_a_subdomain_of_a_suspended_domain_reads_what_its_suspension_left_owed(self):
        row = self.a_list_on_a_subdomain()
        with self.captureOnCommitCallbacks(execute=True):
            block_domain(domain="remote.example", severity=SUSPEND)
        self.assertEqual(self.read(row).outcome, "suspended")

        with self.captureOnCommitCallbacks(execute=True):
            block_domain(domain="s1.remote.example", severity=LIMIT)

        self.assertEqual(claim_due(now=timezone.now() + READ_DELAY), [row.pk])

    def test_limiting_a_subdomain_a_block_of_no_severity_left_suspended_reads_what_is_owed(self):
        row = self.a_list_on_a_subdomain()
        with self.captureOnCommitCallbacks(execute=True):
            block_domain(domain="remote.example", severity=SUSPEND)
            block_domain(
                domain="s1.remote.example",
                severity=FediDomainBlock.Severity.NOOP,
                reject_reports=True,
            )
        self.assertEqual(self.read(row).outcome, "suspended")

        with self.captureOnCommitCallbacks(execute=True):
            block_domain(domain="s1.remote.example", severity=LIMIT)

        self.assertEqual(claim_due(now=timezone.now() + READ_DELAY), [row.pk])

    def test_limiting_a_subdomain_of_a_suspended_domain_reads_no_list_with_nothing_owed(self):
        row = self.a_list_on_a_subdomain()
        FediRemoteList.objects.filter(pk=row.pk).update(items_updated=row.updated)
        with self.captureOnCommitCallbacks(execute=True):
            block_domain(domain="remote.example", severity=SUSPEND)

        with self.captureOnCommitCallbacks(execute=True):
            block_domain(domain="s1.remote.example", severity=LIMIT)

        row.refresh_from_db()
        self.assertIsNone(row.read_after)

    def test_limiting_a_subdomain_of_a_domain_never_suspended_reads_none_of_its_lists(self):
        for parent in (None, LIMIT):
            with self.subTest(parent=parent):
                row = self.a_list_on_a_subdomain()
                if parent:
                    with self.captureOnCommitCallbacks(execute=True):
                        block_domain(domain="remote.example", severity=parent)

                with self.captureOnCommitCallbacks(execute=True):
                    block_domain(domain="s1.remote.example", severity=LIMIT)

                row.refresh_from_db()
                self.assertIsNone(row.read_after)
                row.delete()
                FediRemoteActor.objects.filter(pk=row.remote_actor_id).delete()

    def test_a_list_read_while_its_server_was_suspended_is_read_once_it_is_only_limited(self):
        done = self.a_list_with_nothing_owed()
        row = self.inline(work(1))
        pages = "https://remote.example/lists/3/items?page=1"
        walk = self.absorb(index=3, list_id="https://remote.example/lists/3/", first=pages)
        with self.captureOnCommitCallbacks(execute=True):
            block_domain(domain="remote.example", severity=SUSPEND)
        self.assertEqual(self.read(row).outcome, "suspended")
        self.assertEqual(self.read(walk).outcome, "suspended")

        with self.captureOnCommitCallbacks(execute=True):
            block_domain(domain="remote.example", severity=LIMIT)

        self.assertEqual(claim_due(now=timezone.now() + READ_DELAY), [row.pk])
        FediRemoteList.objects.filter(pk=row.pk).update(read_after=None, read_held_until=None)
        self.assertEqual(claim_due(now=timezone.now() + READ_DELAY), [walk.pk])
        done.refresh_from_db()
        self.assertIsNone(done.read_after)
