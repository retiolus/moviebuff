"""A stranger naming an address on a site costs that site's own accounts nothing.

Any member can have a stranger's outbox read here, and what her notes name is up to
her. The site named is still asked only so much, and its own traffic goes on.
"""

import json
from unittest.mock import patch
from urllib.parse import urlparse

import requests
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse

from fedi.answers import absorb_answered_note
from fedi.models import FediFollowing, FediRemoteActivity, FediRemoteActor, FediRemoteReview
from fedi.services.host_budget import HOST_BUDGET, NAMED_BUDGET, NAMED_TOKENS
from fedi.services.remote_sync import HELD_ENTRIES_PER_SITE
from fedi.services.threads import absorb_thread
from fedi.tasks import process_inbox_activity
from fedi.tests.fakes import A_SIGNATURE, resolving_publicly, streamed_answer
from fedi.tests.test_fetch_thread import note as an_answer
from fedi.views import inbox
from movies.models import Movie
from tv.models import FediRemoteTvReview, TvShow

AP = "https://www.w3.org/ns/activitystreams#Public"
AP_CT = 'application/ld+json; profile="https://www.w3.org/ns/activitystreams"'
MAL = "https://mal.example/users/mallory"
CAROL = "https://victim.example/users/carol"
FILM = "https://victim.example/movie/1"
SERIES = "https://victim.example/tv/1"
MAL_DOCUMENT = {
    "id": MAL,
    "type": "Person",
    "preferredUsername": "mallory",
    "outbox": f"{MAL}/outbox",
}
DOCUMENTS = {
    FILM: {
        "id": FILM,
        "type": "Movie",
        "external_resources": [{"url": "https://www.themoviedb.org/movie/1398"}],
    },
    SERIES: {
        "id": SERIES,
        "type": "TVShow",
        "external_resources": [{"url": "https://www.themoviedb.org/tv/1396"}],
    },
}


def answering(status, **headers):
    answer = streamed_answer(b"{}")
    answer.status_code = status
    answer.headers.update(headers)
    return answer


class Network:
    """The named site: its documents answer, a dead address and a path that fails do not."""

    def __init__(self):
        self.asked = []

    def get(self, url, _addresses, **_kwargs):
        self.asked.append(url)
        parsed = urlparse(url)
        if parsed.port == 81 or parsed.hostname == "status.victim.example":
            raise requests.ConnectionError("refused")
        if parsed.path.startswith("/fails"):
            return answering(503, **{"Retry-After": "1800"})
        if url in DOCUMENTS:
            return streamed_answer(json.dumps(DOCUMENTS[url]).encode())
        return answering(404)


def her_note(n, *, names):
    return {
        "id": f"https://mal.example/notes/{n}",
        "type": "Note",
        "attributedTo": MAL,
        "to": [AP],
        "tag": [{"type": "Movie", "href": names, "name": "It"}],
        "rating": 4.0,
    }


def her_answer(n, *, to):
    return {
        "id": f"https://mal.example/notes/{n}",
        "type": "Note",
        "attributedTo": MAL,
        "to": [AP],
        "inReplyTo": to,
        "content": "<p>x</p>",
    }


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class AStrangersVisitTestCase(TestCase):
    def setUp(self):
        # Only a member's request may reach out (moviebuff.throttle.may_reach_out).
        self.client.force_login(get_user_model().objects.create_user(username="signed_in_reader"))
        cache.clear()
        self.addCleanup(cache.clear)
        self.alice = get_user_model().objects.create_user("alice", password="pwd")
        profile = self.alice.userprofile
        profile.fedi_enabled = True
        profile.save()
        self.carol = FediRemoteActor.objects.create(
            id=CAROL, username="carol", host="victim.example", is_moviebuff=True
        )
        FediFollowing.objects.create(
            actor=self.alice.fediactor,
            remote_actor_id=CAROL,
            state=FediFollowing.ACCEPTED,
            follow_ap_id="https://example.com/users/alice/follows/carol",
        )
        self.film = Movie.objects.create(tmdb_id=1398, title="Stalker", overview="The Zone.")
        self.show = TvShow.objects.create(tmdb_id=1396, title="Breaking Bad")
        self.network = Network()
        for patcher in (
            resolving_publicly(),
            patch("fedi.utils.dialling.get", side_effect=self.network.get),
            patch("fedi.tasks._queue_after"),
            patch("fedi.views.schedule_revalidation"),
            patch("fedi.answers.fetch_actor", return_value=MAL_DOCUMENT),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        chains = patch("fedi.tasks.queue_with_backoff")
        self.chains = chains.start()
        self.addCleanup(chains.stop)

    def visit(self, *notes):
        """Open her profile as a member, with a worker reading her outbox as it would."""
        activities = [
            {"id": f"{note['id']}/create", "type": "Create", "actor": MAL, "object": note}
            for note in notes
        ]
        with (
            patch(
                "fedi.views.discover_actor",
                return_value=(MAL, MAL_DOCUMENT, "Mallory", ""),
            ),
            patch("fedi.services.remote_sync.fetch_actor", return_value=MAL_DOCUMENT),
            patch("fedi.services.remote_sync.is_moviebuff_actor", return_value=True),
            patch("fedi.services.remote_sync.is_catalogue_actor", return_value=False),
            patch(
                "fedi.services.remote_sync.collection_pages",
                return_value=iter([(activities, "")]),
            ),
            self.captureOnCommitCallbacks(execute=True),
        ):
            page = self.client.get(reverse("remote_profile", args=["mal.example", "mallory"]))
        self.assertEqual(page.status_code, 200)
        self.assertTrue(FediRemoteActivity.objects.filter(remote_actor_id=MAL).exists())
        self.asked_for_her, self.chains_for_her = len(self.network.asked), self.chains.call_count
        self.chains.reset_mock()
        self.network.asked.clear()

    def carol_delivers(self, n, **note):
        note_id = f"https://victim.example/notes/{n}"
        activity = {
            "id": f"{note_id}/create",
            "type": "Create",
            "actor": CAROL,
            "to": [AP],
            "object": {"id": note_id, "type": "Note", "attributedTo": CAROL, "to": [AP], **note},
        }
        request = RequestFactory().post(
            "/users/alice/inbox",
            json.dumps(activity),
            content_type=AP_CT,
            HTTP_SIGNATURE=A_SIGNATURE,
        )
        with (
            patch("fedi.tasks.verify_http_signature") as verify,
            patch("fedi.views.process_inbox_activity.delay") as queued,
            patch("fedi.tasks._queue") as self.chased,
            self.captureOnCommitCallbacks(execute=True),
        ):
            verify.return_value = ({"id": CAROL}, f"{CAROL}#main-key")
            queued.side_effect = lambda rec_id: process_inbox_activity(rec_id)
            self.assertEqual(inbox(request, "alice").status_code, 202)

    def assert_her_entries_are_filed_at_once(self):
        self.carol_delivers(
            1, rating=4.0, tag=[{"type": "Movie", "href": FILM, "name": "It"}], content="good"
        )
        self.carol_delivers(
            2,
            rating=3.0,
            watchState="complete",
            tag=[{"type": "TVShow", "href": SERIES, "name": "It"}],
            content="good",
        )

        self.assertEqual(self.network.asked, [FILM, SERIES])
        self.chains.assert_not_called()
        self.assertEqual(FediRemoteReview.objects.get(remote_actor_id=CAROL).movie, self.film)
        self.assertEqual(FediRemoteTvReview.objects.get(remote_actor_id=CAROL).show, self.show)


class HerNotesNamingASiteTests(AStrangersVisitTestCase):
    def test_a_dead_port_leaves_the_site_s_entries_filed(self):
        self.visit(her_note(1, names="https://victim.example:81/x"))

        self.assert_her_entries_are_filed_at_once()

    def test_a_dead_name_below_the_site_leaves_its_entries_filed(self):
        self.visit(her_note(1, names="https://status.victim.example/x"))

        self.assert_her_entries_are_filed_at_once()

    def test_a_path_that_fails_and_asks_for_half_an_hour_leaves_its_entries_filed(self):
        self.visit(her_note(1, names="https://victim.example/fails"))

        self.assert_her_entries_are_filed_at_once()

    def test_a_chain_share_spent_on_the_site_s_failures_is_hers(self):
        self.visit(
            *[her_note(n, names=f"https://victim.example/fails/{n}") for n in range(25)],
        )

        self.assert_her_entries_are_filed_at_once()

    def test_a_page_emptying_what_may_be_asked_leaves_the_site_s_own(self):
        self.visit(*[her_note(n, names=f"https://victim.example/m/{n}") for n in range(60)])

        self.assertEqual(
            HOST_BUDGET.consume("victim.example")[2],
            HOST_BUDGET.capacity - 1,
        )
        self.assert_her_entries_are_filed_at_once()

    def test_what_she_named_is_asked_only_so_much_and_what_waits_is_on_her_share(self):
        self.visit(*[her_note(n, names=f"https://victim.example/m/{n}") for n in range(60)])

        self.assertEqual(self.asked_for_her, NAMED_TOKENS)
        self.assertEqual(self.chains_for_her, HELD_ENTRIES_PER_SITE)


class HerAnswersNamingASiteTests(AStrangersVisitTestCase):
    def test_an_answered_post_she_names_leaves_the_chase_of_the_site_s_own(self):
        self.visit(*[her_answer(n, to=f"https://victim.example/held/{n}") for n in range(70)])

        self.carol_delivers(1, inReplyTo="https://victim.example/notes/asked", content="x")

        chased = [call.args[1:] for call in self.chased.call_args_list]
        self.assertEqual(chased, [("https://victim.example/notes/asked", 1, CAROL)])
        self.assertEqual(
            HOST_BUDGET.consume("victim.example")[2],
            HOST_BUDGET.capacity - 1,
        )

    def test_a_post_she_names_is_read_of_what_may_be_asked_and_so_is_what_it_answers(self):
        upper = "https://victim.example/notes/upper"
        lower = "https://victim.example/notes/lower"
        document = {
            "id": lower,
            "type": "Note",
            "attributedTo": CAROL,
            "to": [AP],
            "inReplyTo": upper,
            "content": "<p>x</p>",
        }
        with (
            patch(
                "fedi.utils.dialling.get",
                side_effect=lambda *_a, **_k: streamed_answer(json.dumps(document).encode()),
            ),
            patch("fedi.answers.fetch_actor", return_value={"id": CAROL}),
            patch("fedi.tasks._queue") as queued,
        ):
            absorb_answered_note(lower, 1, "https://mal.example/notes/1")

        self.assertEqual(queued.call_args.args[1:], (upper, 2, "https://mal.example/notes/1"))
        self.assertEqual(
            HOST_BUDGET.consume("victim.example")[2],
            HOST_BUDGET.capacity - 1,
        )

    def test_what_a_site_s_own_answer_answers_on_it_is_read_from_its_own(self):
        with patch("fedi.utils.dialling.get", return_value=answering(404)):
            absorb_answered_note(
                "https://victim.example/notes/asked", 1, "https://victim.example/notes/answer"
            )

        self.assertAlmostEqual(
            HOST_BUDGET.consume("victim.example")[2], HOST_BUDGET.capacity - 2, delta=0.5
        )
        self.assertEqual(NAMED_BUDGET.consume("victim.example")[2], NAMED_TOKENS - 1)


class AWalkOfAConversationTests(AStrangersVisitTestCase):
    def a_post_of(self, author, note_id, replies):
        return FediRemoteActivity.objects.create(
            remote_actor_id=author,
            ap_id=f"{note_id}/create",
            type="Create",
            payload={
                "type": "Create",
                "actor": author,
                "object": {
                    "id": note_id,
                    "type": "Note",
                    "attributedTo": author,
                    "replies": replies,
                },
            },
        )

    def test_a_hold_she_caused_leaves_the_conversations_of_the_site_read(self):
        post = "https://victim.example/notes/carols"
        self.a_post_of(CAROL, post, f"{post}/replies")
        self.visit(her_note(1, names="https://victim.example:443/fails"))

        with patch("fedi.services.threads.collection_items", return_value=[]) as listing:
            absorb_thread(post)

        listing.assert_called_once()

    def test_what_a_walk_under_her_post_finds_on_a_site_spends_nothing_of_its_own(self):
        FediRemoteActor.objects.create(id=MAL, username="mallory", host="mal.example")
        post = "https://mal.example/notes/hers"
        real = "https://victim.example/notes/real"
        below = "https://victim.example/notes/below"
        self.a_post_of(MAL, post, f"{post}/replies")
        documents = {
            real: an_answer(real, author=CAROL, answers=post, replies=f"{real}/replies"),
            below: an_answer(below, author=CAROL, answers=real),
        }
        listed = {post: [real], real: [below]}

        def collection_of(_collection, *, reference_uri, admit, **_kwargs):
            admit()
            return listed.get(reference_uri, [])

        with (
            patch("fedi.utils.dialling.get") as dial,
            patch("fedi.services.threads.collection_items", side_effect=collection_of),
            patch("fedi.answers.fetch_actor", return_value={"id": CAROL}),
        ):
            dial.side_effect = lambda url, *_a, **_k: streamed_answer(
                json.dumps(documents[url]).encode()
            )
            read = absorb_thread(post)

        self.assertEqual(read["asked"], 2)
        self.assertEqual(
            HOST_BUDGET.consume("victim.example")[2],
            HOST_BUDGET.capacity - 1,
        )
        self.assertTrue(HOST_BUDGET.has_room("mal.example"))

    def test_what_a_walk_under_a_site_s_post_finds_on_it_is_read_from_its_own(self):
        post = "https://victim.example/notes/carols"
        answer = "https://victim.example/notes/answer"
        self.a_post_of(CAROL, post, f"{post}/replies")

        with (
            patch("fedi.utils.dialling.get", return_value=answering(404)),
            patch("fedi.services.threads.collection_items", return_value=[answer]),
        ):
            absorb_thread(post)

        self.assertAlmostEqual(
            HOST_BUDGET.consume("victim.example")[2], HOST_BUDGET.capacity - 2, delta=0.5
        )
        self.assertEqual(NAMED_BUDGET.consume("victim.example")[2], NAMED_TOKENS - 1)
