"""Going to get the answers a peer's post has on the server that holds it.

They were written to an audience that did not include this server, so the only
way they reach it is by being asked for. What that walk must not do is trust the
collection it is reading, follow it for ever, or bring back somebody's words on
another server's say-so.
"""

import json
import time
import uuid
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlparse

import requests
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse

from fedi.models import (
    FediActivity,
    FediActor,
    FediFollowing,
    FediInboxActivity,
    FediRemoteActivity,
    FediRemoteActor,
    FediReply,
)
from fedi.services.host_budget import HOST_BUDGET, NAMED_WINDOW
from fedi.services.threads import (
    MAX_ANSWERS,
    WALK_SECONDS,
    absorb_thread,
    ask_for_thread,
    thread_walked,
    thread_walking,
)
from fedi.tasks import POST_READ_TIME_LIMIT
from fedi.tests.fakes import A_PUBLIC_ADDRESS, ServedBody, resolving_publicly, streamed_answer
from moviebuff.throttle import within_budget

PEER = "https://peer.example/actors/bob"
POST = "https://peer.example/notes/the-post"
STRANGER = "https://mamot.example/users/someone"
ANSWER = "https://mamot.example/notes/an-answer"
DEEPER = "https://mamot.example/notes/an-answer-to-that"


def note(ap_id, *, author, answers, replies=None, content="<p>said something</p>"):
    written = {
        "id": ap_id,
        "type": "Note",
        "attributedTo": author,
        "inReplyTo": answers,
        "content": content,
    }
    if replies:
        written["replies"] = replies
    return written


def actor_doc(actor_id=STRANGER, username="someone", name="Someone"):
    return {"id": actor_id, "preferredUsername": username, "name": name, "url": f"{actor_id}/page"}


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class FetchThreadTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        # The cooldown lives in the cache, and the cache outlives a test.
        FediRemoteActor.objects.create(
            id=PEER, username="bob", display_name="Bob", host="peer.example", is_moviebuff=True
        )
        cls.post = FediRemoteActivity.objects.create(
            remote_actor_id=PEER,
            ap_id="https://peer.example/act/1",
            type="Create",
            payload={
                "type": "Create",
                "actor": PEER,
                "object": {
                    "id": POST,
                    "type": "Note",
                    "attributedTo": PEER,
                    "content": "<p>Watched something</p>",
                    "replies": f"{POST}/replies",
                },
            },
        )

    def walk(self, listed, fetched):
        """Run the walk with a canned collection and canned answers."""
        with (
            patch(
                "fedi.services.threads.collection_items",
                side_effect=lambda collection, **kw: listed.get(collection, []),
            ),
            patch(
                "fedi.services.threads.fetch_ap_object",
                side_effect=lambda address, **kw: fetched.get(address),
            ),
            patch("fedi.answers.fetch_actor", return_value=actor_doc()),
        ):
            return absorb_thread(POST)

    # --- one hostile answer -------------------------------------------------

    def kept(self):
        return set(FediReply.objects.values_list("ap_id", flat=True))

    def test_an_answer_nested_past_what_json_can_read_costs_only_itself(self):
        hostile = "https://evil.example/notes/1"
        fine = json.dumps(note(ANSWER, author=STRANGER, answers=POST)).encode()
        FediRemoteActor.objects.create(id=STRANGER, username="someone", host="mamot.example")

        def answered(url, **_kwargs):
            return streamed_answer(b"[" * 20_000 if url == hostile else fine)

        with (
            patch(
                "fedi.services.threads.collection_items",
                side_effect=lambda collection, **kw: [hostile, ANSWER],
            ),
            resolving_publicly(),
            patch("fedi.utils.signed_get", side_effect=answered),
        ):
            absorb_thread(POST)

        self.assertEqual(self.kept(), {ANSWER})

    def test_an_answer_no_database_can_store_costs_only_itself(self):
        hostile = "https://mamot.example/notes/hostile"
        for label, content in (("surrogate", "<p>x\ud800</p>"), ("nul", "<p>x\x00</p>")):
            with self.subTest(label):
                FediReply.objects.all().delete()
                read = self.walk(
                    {f"{POST}/replies": [hostile, ANSWER]},
                    {
                        hostile: note(hostile, author=STRANGER, answers=POST, content=content),
                        ANSWER: note(ANSWER, author=STRANGER, answers=POST),
                    },
                )

                self.assertEqual(self.kept(), {ANSWER})
                self.assertEqual(read, {"asked": 2, "kept": 1})

    def test_an_answer_the_moderators_hold_or_turned_away_is_not_walked_in(self):
        turned_away = "https://mamot.example/notes/turned-away"
        recipient = get_user_model().objects.create_user(username="member", password="pwd")
        recipient.userprofile.fedi_enabled = True
        recipient.userprofile.save()
        for note_id, status in (
            (ANSWER, FediInboxActivity.HELD),
            (turned_away, FediInboxActivity.REJECTED),
        ):
            FediInboxActivity.objects.create(
                actor=recipient.fediactor,
                body="{}",
                status=status,
                held_reasons=["mentions"],
                held_actor={"id": STRANGER},
                held_note_id=note_id,
                held_sender=STRANGER,
            )

        read = self.walk(
            {f"{POST}/replies": [ANSWER, turned_away, DEEPER]},
            {
                ANSWER: note(ANSWER, author=STRANGER, answers=POST),
                turned_away: note(turned_away, author=STRANGER, answers=POST),
                DEEPER: note(DEEPER, author=STRANGER, answers=POST),
            },
        )

        self.assertEqual(self.kept(), {DEEPER})
        self.assertEqual(read["kept"], 1)

    def test_an_address_no_database_can_look_up_costs_only_itself(self):
        with self.assertLogs("fedi.services.threads", "ERROR"):
            self.walk(
                {f"{POST}/replies": ["https://evil.example/notes/\ud800", ANSWER]},
                {ANSWER: note(ANSWER, author=STRANGER, answers=POST)},
            )

        self.assertEqual(self.kept(), {ANSWER})

    def test_whatever_stops_on_one_answer_leaves_the_next_read(self):
        second = "https://mamot.example/notes/second"
        with (
            patch("fedi.services.threads._keep", side_effect=[RuntimeError("odd"), True]) as filed,
            self.assertLogs("fedi.services.threads", "ERROR"),
        ):
            read = self.walk(
                {f"{POST}/replies": [ANSWER, second]},
                {
                    ANSWER: note(ANSWER, author=STRANGER, answers=POST),
                    second: note(second, author=STRANGER, answers=POST),
                },
            )

        self.assertEqual(filed.call_count, 2)
        self.assertEqual(read, {"asked": 2, "kept": 1})

    def test_a_collection_that_cannot_be_read_leaves_the_next_walked(self):
        second = "https://mamot.example/notes/second"
        broken, fine = f"{ANSWER}/replies", f"{second}/replies"

        def listed(collection, **_kwargs):
            if collection == broken:
                raise RecursionError
            return {f"{POST}/replies": [ANSWER, second], fine: [DEEPER]}[collection]

        answers = {
            ANSWER: note(ANSWER, author=STRANGER, answers=POST, replies=broken),
            second: note(second, author=STRANGER, answers=POST, replies=fine),
            DEEPER: note(DEEPER, author=STRANGER, answers=second),
        }
        with (
            patch("fedi.services.threads.collection_items", side_effect=listed),
            patch(
                "fedi.services.threads.fetch_ap_object",
                side_effect=lambda address, **kw: answers.get(address),
            ),
            patch("fedi.answers.fetch_actor", return_value=actor_doc()),
            self.assertLogs("fedi.services.threads", "ERROR"),
        ):
            absorb_thread(POST)

        self.assertEqual(self.kept(), {ANSWER, second, DEEPER})

    # --- asking for it -------------------------------------------------------

    def test_opening_a_peer_s_post_asks_its_server_for_the_conversation(self):
        with patch("fedi.tasks._queue") as queued:
            self.client.get(reverse("remote_note", args=[self.post.id]))

        self.assertEqual(queued.call_args.args[1:], (POST,))

    def test_opening_it_again_asks_nothing(self):
        """A thread does not change in the time it takes somebody to read it."""
        with patch("fedi.tasks._queue") as queued:
            self.client.get(reverse("remote_note", args=[self.post.id]))
            self.client.get(reverse("remote_note", args=[self.post.id]))

        self.assertEqual(queued.call_count, 1)

    def test_the_page_that_started_a_walk_redraws_the_thread_until_it_is_over(self):
        """Answers come back while the reader is on the page, and are drawn as they do."""
        page = reverse("remote_note", args=[self.post.id])
        with patch("fedi.tasks._queue"):
            during = self.client.get(page).content.decode()
            thread_walked(POST)
            after = self.client.get(page).content.decode()

        self.assertIn('hx-trigger="every 2s', during)
        self.assertIn("Fetching the rest of the conversation", during)
        self.assertNotIn('hx-trigger="every 2s', after)
        self.assertIn("Nobody has replied yet.", after)

    def test_a_walk_says_it_is_over_even_when_it_fails(self):
        """Or the page would go on asking for a thread that is never coming."""
        from fedi.tasks import fetch_thread_task

        with patch("fedi.tasks._queue"):
            ask_for_thread(POST)
        self.assertTrue(thread_walking(POST))

        with (
            patch("fedi.services.threads.absorb_thread", side_effect=RuntimeError),
            self.assertRaises(RuntimeError),
        ):
            fetch_thread_task(POST)

        self.assertFalse(thread_walking(POST))

    def test_a_post_of_our_own_is_asked_about_too(self):
        # Its own answers all came here; what was said back to one of those was
        # addressed to whoever wrote it, and reached us only by chance.
        with patch("fedi.tasks._queue") as queued:
            asked = ask_for_thread("https://example.com/notes/ours")

        self.assertTrue(asked)
        queued.assert_called_once()

    def test_a_walk_under_our_own_post_starts_at_the_answers_it_holds(self):
        # Nothing to ask about the post itself — this server serves its
        # collection — so the walk begins one level in, at each answer a peer
        # sent us, looking for what was said back to those.
        ours = "https://example.com/notes/ours"
        FediReply.objects.create(
            parent_note_id=ours,
            ap_id=ANSWER,
            author_actor_id=STRANGER,
            author_username="someone",
            content_html="<p>said something</p>",
            published="2026-01-01T00:00:00Z",
            raw=note(ANSWER, author=STRANGER, answers=ours, replies=f"{ANSWER}/replies"),
        )
        with (
            patch(
                "fedi.services.threads.collection_items",
                side_effect=lambda collection, **kw: {f"{ANSWER}/replies": [DEEPER]}.get(
                    collection, []
                ),
            ),
            patch(
                "fedi.services.threads.fetch_ap_object",
                side_effect=lambda address, **kw: {
                    DEEPER: note(DEEPER, author=STRANGER, answers=ANSWER)
                }.get(address),
            ),
            patch("fedi.answers.fetch_actor", return_value=actor_doc()),
        ):
            read = absorb_thread(ours)

        self.assertEqual(read, {"asked": 1, "kept": 1})
        kept = FediReply.objects.get(ap_id=DEEPER)
        self.assertEqual(kept.parent_note_id, ours)
        self.assertEqual(kept.depth, 2)

    # --- walking it ----------------------------------------------------------

    def test_an_answer_named_by_the_collection_is_kept_under_the_post(self):
        read = self.walk(
            {f"{POST}/replies": [ANSWER]},
            {ANSWER: note(ANSWER, author=STRANGER, answers=POST)},
        )

        self.assertEqual(read, {"asked": 1, "kept": 1})
        kept = FediReply.objects.get(ap_id=ANSWER)
        self.assertEqual(kept.parent_note_id, POST)
        self.assertEqual(kept.author_username, "someone")

    def test_the_post_reads_it_afterwards(self):
        self.walk(
            {f"{POST}/replies": [ANSWER]},
            {ANSWER: note(ANSWER, author=STRANGER, answers=POST, content="<p>loved it</p>")},
        )

        with patch("fedi.tasks._queue"):
            page = self.client.get(reverse("remote_note", args=[self.post.id])).content.decode()

        self.assertIn("loved it", page)
        self.assertIn("Someone", page)

    def test_an_answer_to_an_answer_is_reached(self):
        read = self.walk(
            {f"{POST}/replies": [ANSWER], f"{ANSWER}/replies": [DEEPER]},
            {
                ANSWER: note(ANSWER, author=STRANGER, answers=POST, replies=f"{ANSWER}/replies"),
                DEEPER: note(DEEPER, author=STRANGER, answers=ANSWER),
            },
        )

        self.assertEqual(read["kept"], 2)
        self.assertEqual(FediReply.objects.get(ap_id=DEEPER).depth, 2)

    def test_an_answer_that_answers_something_else_is_left_where_it_is(self):
        """A collection is a claim; the answer itself says what it answers."""
        read = self.walk(
            {f"{POST}/replies": [ANSWER]},
            {ANSWER: note(ANSWER, author=STRANGER, answers="https://mamot.example/notes/other")},
        )

        self.assertEqual(read, {"asked": 1, "kept": 0})
        self.assertFalse(FediReply.objects.exists())

    def test_an_answer_served_for_an_author_on_another_server_is_refused(self):
        read = self.walk(
            {f"{POST}/replies": [ANSWER]},
            {ANSWER: note(ANSWER, author=PEER, answers=POST)},
        )

        self.assertEqual(read["kept"], 0)

    def test_a_document_that_is_not_the_answer_asked_for_is_refused(self):
        read = self.walk(
            {f"{POST}/replies": [ANSWER]},
            {ANSWER: note("https://mamot.example/notes/else", author=STRANGER, answers=POST)},
        )

        self.assertEqual(read["kept"], 0)

    def test_words_carried_by_the_collection_are_fetched_and_not_believed(self):
        """A server is authoritative for what it serves under its own name."""
        listed = note(ANSWER, author=STRANGER, answers=POST, content="<p>claimed</p>")
        fetched = note(ANSWER, author=STRANGER, answers=POST, content="<p>actual</p>")

        self.walk({f"{POST}/replies": [listed]}, {ANSWER: fetched})

        self.assertIn("actual", FediReply.objects.get(ap_id=ANSWER).content_html)

    def test_two_collections_naming_each_other_do_not_loop(self):
        read = self.walk(
            {f"{POST}/replies": [ANSWER], f"{ANSWER}/replies": [ANSWER, POST]},
            {ANSWER: note(ANSWER, author=STRANGER, answers=POST, replies=f"{ANSWER}/replies")},
        )

        self.assertEqual(read["asked"], 1)

    def test_a_walk_stops_at_its_ceiling(self):
        many = [f"https://mamot.example/notes/{n}" for n in range(80)]
        answers = {a: note(a, author=STRANGER, answers=POST) for a in many}

        # The ceiling is settled when the module loads, so it is moved here
        # rather than through settings, which would already have been read.
        with patch("fedi.services.threads.MAX_ANSWERS", 5):
            read = self.walk({f"{POST}/replies": many}, answers)

        self.assertEqual(read["asked"], 5)

    def test_the_replies_a_note_names_by_reference_are_reached(self):
        """What the post carries is an id and a type; the walk has to follow it.

        This is the whole path, transport aside: no collection helper is stood
        in for, because the stub is exactly what used to make every thread come
        back empty.
        """
        import json

        served = {
            "type": "Collection",
            "id": f"{POST}/replies",
            "items": [ANSWER],
        }

        class Answered:
            status_code = 200
            headers = {"Content-Type": "application/activity+json"}
            raw = ServedBody(json.dumps(served).encode())
            signed_by = None

            def close(self):
                pass

        with (
            patch("fedi.services.collections.checked_addresses", return_value=[A_PUBLIC_ADDRESS]),
            patch("fedi.services.collections.signed_get", return_value=Answered()),
            patch(
                "fedi.services.threads.fetch_ap_object",
                return_value=note(ANSWER, author=STRANGER, answers=POST),
            ),
            patch("fedi.answers.fetch_actor", return_value=actor_doc()),
        ):
            read = absorb_thread(POST)

        self.assertEqual(read, {"asked": 1, "kept": 1})

    def test_a_post_this_server_does_not_hold_is_not_walked(self):
        self.assertEqual(
            absorb_thread("https://peer.example/notes/never-seen"), {"asked": 0, "kept": 0}
        )

    def test_an_answer_already_here_is_not_fetched_again(self):
        self.walk(
            {f"{POST}/replies": [ANSWER]},
            {ANSWER: note(ANSWER, author=STRANGER, answers=POST, replies=f"{ANSWER}/replies")},
        )

        read = self.walk(
            {f"{POST}/replies": [ANSWER], f"{ANSWER}/replies": [DEEPER]},
            {DEEPER: note(DEEPER, author=STRANGER, answers=ANSWER)},
        )

        # The one already here costs nothing; what answers it is still reached.
        self.assertEqual(read, {"asked": 1, "kept": 1})


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class ThreadReachesTheReaderTests(TestCase):
    """What a member ends up seeing, which is the whole point of the walk."""

    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user(username="alice", password="pwd")
        profile = cls.user.userprofile
        profile.fedi_enabled = True
        profile.save()
        FediRemoteActor.objects.create(
            id=PEER, username="bob", display_name="Bob", host="peer.example", is_moviebuff=True
        )
        cls.post = FediRemoteActivity.objects.create(
            remote_actor_id=PEER,
            ap_id=f"https://peer.example/act/{uuid.uuid4()}",
            type="Create",
            payload={
                "type": "Create",
                "actor": PEER,
                "object": {
                    "id": POST,
                    "type": "Note",
                    "attributedTo": PEER,
                    "content": "<p>Watched something</p>",
                    "replies": f"{POST}/replies",
                },
            },
        )

    def test_the_count_on_the_post_follows_what_the_walk_brought_back(self):
        with (
            patch("fedi.services.threads.collection_items", return_value=[ANSWER]),
            patch(
                "fedi.services.threads.fetch_ap_object",
                return_value=note(ANSWER, author=STRANGER, answers=POST),
            ),
            patch("fedi.answers.fetch_actor", return_value=actor_doc()),
        ):
            absorb_thread(POST)

        with patch("fedi.tasks._queue"):
            page = self.client.get(reverse("remote_note", args=[self.post.id])).content.decode()

        self.assertIn("1 reply", page)

    def test_a_thread_under_a_post_for_followers_is_asked_as_the_member_it_is_for(self):
        reader = get_user_model().objects.create_user(username="dave", password="pwd").fediactor
        FediFollowing.objects.create(
            actor=reader, remote_actor_id=PEER, state=FediFollowing.ACCEPTED
        )
        self.post.payload["object"]["to"] = [f"{PEER}/followers"]
        self.post.save()
        at_home = "https://peer.example/notes/an-answer"
        asked = {}

        def listing(collection, **kw):
            asked[collection] = kw.get("signer")
            return [at_home, ANSWER]

        def fetching(address, **kw):
            asked[address] = kw.get("signer")

        with (
            patch("fedi.services.threads.collection_items", side_effect=listing),
            patch("fedi.services.threads.fetch_ap_object", side_effect=fetching),
        ):
            absorb_thread(POST)

        self.assertEqual(asked[f"{POST}/replies"], reader)
        self.assertEqual(asked[at_home], reader)
        # Another server is asked as this one: it would learn who reads what here.
        self.assertIsNone(asked[ANSWER])

    def test_a_public_one_is_asked_as_the_server(self):
        asked = {}

        def listing(collection, **kw):
            asked[collection] = kw.get("signer")
            return []

        with patch("fedi.services.threads.collection_items", side_effect=listing):
            absorb_thread(POST)

        self.assertIsNone(asked[f"{POST}/replies"])

    def test_an_answer_handed_over_inside_its_create_keeps_its_audience(self):
        reader = get_user_model().objects.create_user(username="dave", password="pwd").fediactor
        FediFollowing.objects.create(
            actor=reader, remote_actor_id=PEER, state=FediFollowing.ACCEPTED
        )
        self.post.payload["object"]["to"] = [f"{PEER}/followers"]
        self.post.save()
        at_home = "https://peer.example/notes/an-answer"
        wrapped = {
            "type": "Create",
            "actor": PEER,
            "to": [f"{PEER}/followers"],
            "object": note(at_home, author=PEER, answers=POST),
        }

        with (
            patch("fedi.services.threads.collection_items", return_value=[at_home]),
            patch("fedi.services.threads.fetch_ap_object", return_value=wrapped),
            patch("fedi.answers.fetch_actor", return_value=actor_doc(PEER, "bob", "Bob")),
        ):
            absorb_thread(POST)

        kept = FediReply.objects.get(ap_id=at_home)
        self.assertEqual(kept.audience, "followers")
        self.assertFalse(FediReply.objects.readable_by(None).filter(pk=kept.pk).exists())


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class WhatAWalkSpendsTests(TestCase):
    """One site's slow answers cost that site's budget, and the others are still read."""

    HONEST = "https://mamot.example/notes/honest"

    @classmethod
    def setUpTestData(cls):
        cls.clock = 1000.0
        cls.asked = []
        FediRemoteActor.objects.create(
            id=PEER, username="bob", display_name="Bob", host="peer.example", is_moviebuff=True
        )
        FediRemoteActivity.objects.create(
            remote_actor_id=PEER,
            ap_id="https://peer.example/act/1",
            type="Create",
            payload={
                "type": "Create",
                "actor": PEER,
                "object": {"id": POST, "type": "Note", "attributedTo": PEER, "replies": "listed"},
            },
        )

    def setUp(self):
        ticking = SimpleNamespace(monotonic=lambda: self.clock)
        for patcher in (
            resolving_publicly(),
            patch("fedi.services.threads.time", ticking),
            patch("fedi.services.host_budget.time", ticking),
            patch("fedi.answers.fetch_actor", return_value=actor_doc()),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        timed = patch("fedi.utils.time", wraps=time)
        timed.start().monotonic.side_effect = lambda: self.clock
        self.addCleanup(timed.stop)

    def answer_to(self, url):
        answer = note(url, author=STRANGER, answers=POST)
        return streamed_answer(json.dumps(answer).encode())

    def dial(self, slow, *, seconds=25, trouble=None):
        """The network: an address on a host in ``slow`` takes ``seconds``, the rest none."""

        def get(url, _addresses, **_kwargs):
            self.asked.append(url)
            if urlparse(url).hostname in slow:
                self.clock += seconds
                if trouble is not None:
                    raise trouble
                return streamed_answer(b"{}")
            return self.answer_to(url)

        return patch("fedi.utils.dialling.get", side_effect=get)

    def walk(self, listed, *args, **kwargs):
        with (
            patch("fedi.services.threads.collection_items", return_value=listed),
            self.dial(*args, **kwargs),
        ):
            return absorb_thread(POST)

    def slow_answers(self, count, host="slow.example"):
        return [f"https://{host}/notes/{n}" for n in range(count)]

    def test_a_hosts_slow_answers_leave_the_answers_behind_them_read(self):
        read = self.walk([*self.slow_answers(13), self.HONEST], {"slow.example"})

        self.assertEqual(read["kept"], 1)
        self.assertLess(self.clock - 1000.0, 120)
        self.assertIn(self.HONEST, self.asked)

    def test_minted_names_share_their_sites_budget(self):
        listed = [f"https://a{n}.slow.example/notes/1" for n in range(13)]

        read = self.walk([*listed, self.HONEST], {f"a{n}.slow.example" for n in range(13)})

        self.assertEqual(read["kept"], 1)
        self.assertLess(self.clock - 1000.0, 120)

    def test_a_host_failing_is_passed_over_at_once(self):
        read = self.walk(
            [*self.slow_answers(13), self.HONEST],
            {"slow.example"},
            trouble=requests.Timeout("slow"),
        )

        self.assertEqual(read, {"asked": 2, "kept": 1})
        self.assertEqual(self.clock - 1000.0, 25)

    def test_an_address_that_failed_is_not_asked_on_the_next_walk(self):
        slow = self.slow_answers(1)
        self.walk(slow, {"slow.example"}, trouble=requests.Timeout("slow"))
        self.asked.clear()
        cache.delete("fedi:hb-named:held:slow.example:443")

        self.walk(slow, {"slow.example"}, trouble=requests.Timeout("slow"))

        self.assertEqual(self.asked, [])

    def test_an_address_passed_over_for_its_host_is_asked_on_the_next_walk(self):
        self.walk(self.slow_answers(5), {"slow.example"}, trouble=requests.Timeout("slow"))
        self.asked.clear()
        cache.delete("fedi:hb-named:held:slow.example:443")
        self.clock += NAMED_WINDOW

        self.walk(self.slow_answers(5), {"slow.example"}, trouble=requests.Timeout("slow"))

        self.assertEqual(self.asked, [self.slow_answers(5)[1]])

    def test_a_walk_over_many_slow_sites_ends_before_the_limit_it_would_be_killed_at(self):
        sites = {f"site{n}.example" for n in range(30)}
        listed = [f"https://{site}/notes/1" for site in sorted(sites)]

        with self.assertLogs("fedi", level="INFO") as noted:
            read = self.walk(listed, sites)

        self.assertLessEqual(self.clock - 1000.0, WALK_SECONDS + 25)
        self.assertLess(self.clock - 1000.0, POST_READ_TIME_LIMIT)
        self.assertEqual(read["asked"], WALK_SECONDS // 25 + 1)
        self.assertTrue(any("thread.read" in line for line in noted.output))

    def test_a_walk_out_of_time_opens_no_collection_under_what_it_read(self):
        def get(url, _addresses, **_kwargs):
            if url != ANSWER:
                return self.answer_to(url)
            self.clock += WALK_SECONDS
            answer = note(ANSWER, author=STRANGER, answers=POST, replies="deeper")
            return streamed_answer(json.dumps(answer).encode())

        listings = []

        def listing(collection, **_kwargs):
            listings.append(collection)
            return [ANSWER]

        with (
            patch("fedi.services.threads.collection_items", side_effect=listing),
            patch("fedi.utils.dialling.get", side_effect=get),
        ):
            read = absorb_thread(POST)

        self.assertEqual(read["kept"], 1)
        self.assertEqual(listings, ["listed"])

    def test_what_went_unasked_is_not_counted_against_the_walk(self):
        read = self.walk([*self.slow_answers(MAX_ANSWERS * 2), self.HONEST], {"slow.example"})

        self.assertEqual(read["kept"], 1)
        self.assertLess(read["asked"], 6)

    def test_a_slow_collection_costs_its_host_the_same(self):
        def listing(_collection, **_kwargs):
            self.clock += 40
            return []

        with patch("fedi.services.threads.collection_items", side_effect=listing):
            absorb_thread(POST)

        self.assertLess(HOST_BUDGET.consume("peer.example")[2], 11)

    def test_the_pages_of_a_collection_draw_on_the_budget(self):
        while HOST_BUDGET.consume("peer.example")[0]:
            pass
        with (
            patch("fedi.services.collections.signed_get") as dial,
            patch("fedi.services.collections.checked_addresses", return_value=[A_PUBLIC_ADDRESS]),
        ):
            held = FediRemoteActivity.objects.get()
            held.payload["object"]["replies"] = f"{POST}/replies"
            held.save()
            absorb_thread(POST)

        dial.assert_not_called()

    def test_a_host_left_alone_has_its_collection_left_alone(self):
        HOST_BUDGET.hold("peer.example:443")

        with patch("fedi.services.threads.collection_items") as listing:
            absorb_thread(POST)

        listing.assert_not_called()


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
    FEDI_DISCOVER_RATELIMIT=3,
)
class AVisitorsWalksTests(TestCase):
    """Opening a post sends a worker after its conversation, for a visitor within a budget."""

    @classmethod
    def setUpTestData(cls):
        FediRemoteActor.objects.create(
            id=PEER, username="bob", display_name="Bob", host="peer.example", is_moviebuff=True
        )

    def setUp(self):
        self.posts = [self.post(n) for n in range(5)]

    def post(self, n):
        note_id = f"https://peer.example/notes/{n}"
        return FediRemoteActivity.objects.create(
            remote_actor_id=PEER,
            ap_id=f"{note_id}/create",
            type="Create",
            payload={
                "type": "Create",
                "actor": PEER,
                "to": ["https://www.w3.org/ns/activitystreams#Public"],
                "object": {
                    "id": note_id,
                    "type": "Note",
                    "attributedTo": PEER,
                    "to": ["https://www.w3.org/ns/activitystreams#Public"],
                    "content": "<p>Watched something</p>",
                    "replies": f"{note_id}/replies",
                },
            },
        )

    def open(self, post, **extra):
        return self.client.get(reverse("remote_note", args=[post.pk]), **extra)

    def walks_set_off(self, *opened, **extra):
        with patch("fedi.tasks.fetch_thread_task.delay") as walk:
            for post in opened:
                self.assertEqual(self.open(post, **extra).status_code, 200)
        return walk.call_count

    def test_a_visitor_sets_off_so_many_walks_and_still_reads_the_posts(self):
        self.assertEqual(self.walks_set_off(*self.posts), 3)

    def test_another_address_has_its_own_budget(self):
        self.walks_set_off(*self.posts[:3])

        self.assertEqual(self.walks_set_off(self.posts[3], REMOTE_ADDR="192.0.2.77"), 1)

    def test_a_member_is_not_counted(self):
        self.client.force_login(get_user_model().objects.create_user("reader", password="x"))

        self.assertEqual(self.walks_set_off(*self.posts), 5)

    def test_a_post_whose_walk_was_just_asked_for_costs_nothing(self):
        self.walks_set_off(self.posts[0])

        self.assertEqual(self.walks_set_off(*[self.posts[0]] * 5), 0)
        self.assertEqual(self.walks_set_off(self.posts[1], self.posts[2]), 2)

    def test_a_refused_walk_leaves_the_post_for_the_next_reader(self):
        self.walks_set_off(*self.posts[:3])
        self.assertEqual(self.walks_set_off(self.posts[3]), 0)

        self.assertEqual(self.walks_set_off(self.posts[3], REMOTE_ADDR="192.0.2.77"), 1)

    def test_a_visitor_past_it_can_still_look_an_account_up(self):
        self.walks_set_off(*self.posts)

        self.assertTrue(
            within_budget(
                "fedi:discover", "127.0.0.1", settings.FEDI_DISCOVER_RATELIMIT, window=3600
            )
        )

    def test_a_post_of_ours_counts_the_same(self):
        member = get_user_model().objects.create_user("alice", password="x")
        member.userprofile.fedi_enabled = True
        member.userprofile.save()
        actor = FediActor.objects.get(user=member)
        pages = []
        for _ in range(5):
            note_uuid = uuid.uuid4()
            FediActivity.objects.create(
                actor=actor,
                ap_id=f"https://example.com/activities/{uuid.uuid4()}",
                type="Create",
                visibility="public",
                payload={
                    "type": "Create",
                    "object": {
                        "id": f"https://example.com/notes/{note_uuid}",
                        "type": "Note",
                        "content": "<p>Watched</p>",
                        "attributedTo": actor.actor_id,
                    },
                },
            )
            pages.append(f"/notes/{note_uuid}")

        with patch("fedi.tasks.fetch_thread_task.delay") as walk:
            for page in pages:
                self.assertEqual(self.client.get(page).status_code, 200)

        self.assertEqual(walk.call_count, 3)
