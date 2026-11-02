"""Going to get the answers a peer's post has on the server that holds it.

They were written to an audience that did not include this server, so the only
way they reach it is by being asked for. What that walk must not do is trust the
collection it is reading, follow it for ever, or bring back somebody's words on
another server's say-so.
"""

import json
import uuid
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse

from fedi.models import FediFollowing, FediRemoteActivity, FediRemoteActor, FediReply
from fedi.services.threads import absorb_thread, ask_for_thread, thread_walked, thread_walking
from fedi.tests.fakes import A_PUBLIC_ADDRESS, ServedBody, resolving_publicly, streamed_answer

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
    def setUp(self):
        # The cooldown lives in the cache, and the cache outlives a test.
        cache.clear()
        FediRemoteActor.objects.create(
            id=PEER, username="bob", display_name="Bob", host="peer.example", is_moviebuff=True
        )
        self.post = FediRemoteActivity.objects.create(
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

    def setUp(self):
        cache.clear()
        self.user = get_user_model().objects.create_user(username="alice", password="pwd")
        profile = self.user.userprofile
        profile.fedi_enabled = True
        profile.save()
        FediRemoteActor.objects.create(
            id=PEER, username="bob", display_name="Bob", host="peer.example", is_moviebuff=True
        )
        self.post = FediRemoteActivity.objects.create(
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
