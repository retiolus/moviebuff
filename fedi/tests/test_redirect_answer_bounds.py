"""A peer answering "over there" costs a bounded read at every door out of this server.

``requests`` reads a redirect's whole body, inflated, even with redirects off and
even when told to stream, before the call returns. Only a real exchange shows it:
a mock of the dial has no ``Session.send`` in it.
"""

import gzip
import tracemalloc
from contextlib import suppress
from unittest.mock import patch

import requests
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse

from connectors.jellyfin_connector import JellyfinConnector
from connectors.media_server import ServerRefused
from fedi import tasks
from fedi.models import FediActivity, FediDelivery, FediFollower
from fedi.services.collections import fetch_page
from fedi.services.refresher import _http_get_ap
from fedi.tests.fakes import AnsweringPeer, answer
from fedi.utils import (
    HttpSignatureError,
    fetch_actor,
    fetch_ap_object,
    nodeinfo_of_host,
    post_activity,
    post_as_it_was_signed,
    webfinger_document,
)
from moviebuff import dialling

INFLATED = 32 * 1024 * 1024
SQUEEZED = gzip.compress(b"x" * INFLATED)
# Read whole, one of these answers peaks at twice INFLATED.
PEAK_ALLOWED = 4 * 1024 * 1024
LOOPBACK = ["127.0.0.1"]
REDIRECTS = (
    b"301 Moved",
    b"302 Found",
    b"303 See Other",
    b"307 Temporary Redirect",
    b"308 Permanent Redirect",
)


def a_bomb_saying_over_there(status=REDIRECTS[0]) -> bytes:
    return answer(status, SQUEEZED, b"Content-Encoding: gzip", b"Location: /next")


def a_plain_redirect() -> bytes:
    return answer(REDIRECTS[0], b"", b"Location: /next")


@override_settings(ACTIVITYPUB_DOMAIN="https://example.com")
class RedirectAnswerBoundsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.actor = get_user_model().objects.create_user("alice", password="x").fediactor

    def setUp(self):
        for where in ("fedi.utils", "fedi.services.collections", "fedi.services.refresher"):
            judged = patch(f"{where}.checked_addresses", return_value=LOOPBACK)
            judged.start()
            self.addCleanup(judged.stop)
        judged = patch(
            "connectors.jellyfin_connector.checked_base_url",
            side_effect=lambda url: (url.rstrip("/"), LOOPBACK),
        )
        judged.start()
        self.addCleanup(judged.stop)

    def warm_up(self, door, **served):
        """Go through ``door`` once on a plain redirect, before anything is measured.

        The first time in a process, a door loads the code and templates behind it,
        which is no part of what an answer costs.
        """
        with AnsweringPeer(a_plain_redirect(), **served) as peer:
            found = door(peer)
        if isinstance(found, requests.Response):
            found.close()
        cache.clear()

    def peak_of(self, sent, door):
        self.warm_up(door)
        with AnsweringPeer(sent) as peer:
            tracemalloc.start()
            try:
                found = door(peer)
                _now, peak = tracemalloc.get_traced_memory()
            finally:
                tracemalloc.stop()
        return found, peak

    def test_no_door_inflates_a_redirect(self):
        def host_of(peer):
            return f"drip.test:{peer.port}"

        def unread(door, *refusals):
            def read(peer):
                with suppress(*refusals):
                    return door(peer)

            return read

        doors = {
            "post_activity": lambda p: post_activity(self.actor, p.url("/i"), {"type": "Create"}),
            "post_as_it_was_signed": lambda p: post_as_it_was_signed(p.url("/i"), b"{}", {}),
            "fetch_ap_object": lambda p: fetch_ap_object(p.url("/note")),
            "fetch_actor": unread(lambda p: fetch_actor(p.url("/actor")), HttpSignatureError),
            "webfinger_document": unread(
                lambda p: webfinger_document(host_of(p), "acct:x@drip.test"),
                requests.RequestException,
            ),
            "nodeinfo_of_host": lambda p: nodeinfo_of_host(host_of(p)),
            "fetch_page": lambda p: fetch_page(p.url("/page"), reference_uri=p.url("/outbox")),
            "_http_get_ap": lambda p: _http_get_ap(p.url("/note")),
            "a member's media server": unread(
                lambda p: JellyfinConnector(p.url("")).open_quick_connect(),
                ServerRefused,
            ),
        }
        for label, door in doors.items():
            with self.subTest(label):
                cache.clear()
                _found, peak = self.peak_of(a_bomb_saying_over_there(), door)

                self.assertLess(peak, PEAK_ALLOWED)

    def test_every_redirect_status_stays_bounded_however_it_is_dialled(self):
        def plainly(peer):
            return dialling.get(peer.url("/"), LOOPBACK, timeout=5, stream=True, within=10)

        def following_on_request(peer):
            return dialling.get(
                peer.url("/"), LOOPBACK, timeout=5, stream=True, allow_redirects=True
            )

        for status in REDIRECTS:
            for dial in (plainly, following_on_request):
                with self.subTest(status=status, dial=dial.__name__):
                    found, peak = self.peak_of(a_bomb_saying_over_there(status), dial)

                    self.assertEqual(found.status_code, int(status[:3]))
                    self.assertEqual(found.headers["Location"], "/next")
                    self.assertLess(peak, PEAK_ALLOWED)
                    found.close()

    def test_a_guest_asking_about_a_stranger_reads_no_more(self):
        pages = {
            "search": lambda p: (reverse("search"), {"q": f"@x@drip.test:{p.port}"}),
            "remote profile": lambda p: (
                reverse("remote_profile", args=[f"drip.test:{p.port}", "x"]),
                {},
            ),
        }
        for label, page in pages.items():
            with self.subTest(label):
                cache.clear()

                def view(peer, page=page):
                    path, query = page(peer)
                    return self.client.get(path, query)

                _found, peak = self.peak_of(a_bomb_saying_over_there(), view)

                self.assertLess(peak, 2 * PEAK_ALLOWED)

    def test_a_pinned_call_makes_no_hop_of_its_own_even_when_asked(self):
        with AnsweringPeer(a_bomb_saying_over_there()) as peer:
            found = dialling.get(peer.url("/first"), LOOPBACK, timeout=5, allow_redirects=True)
            found.close()

        self.assertEqual(found.status_code, 301)
        self.assertEqual(peer.asked, ["/first"])

    def test_the_walk_still_reaches_the_document_past_such_an_answer(self):
        document = answer(
            b"200 OK",
            b'{"id": "https://drip.test/next", "type": "Note"}',
            b"Content-Type: application/activity+json",
        )
        self.warm_up(lambda p: fetch_ap_object(p.url("/note")), at={"/next": document})
        with AnsweringPeer(a_bomb_saying_over_there(), at={"/next": document}) as peer:
            tracemalloc.start()
            try:
                found = fetch_ap_object(peer.url("/note"))
                _now, peak = tracemalloc.get_traced_memory()
            finally:
                tracemalloc.stop()

        self.assertEqual(peer.asked, ["/note", "/next"])
        self.assertEqual(found["type"], "Note")
        self.assertLess(peak, PEAK_ALLOWED)

    def test_a_delivery_answered_so_is_written_down_and_tried_again(self):
        activity = FediActivity.objects.create(
            actor=self.actor,
            ap_id="https://example.com/activities/1",
            type="Accept",
            payload={"id": "https://example.com/activities/1", "type": "Accept"},
            visibility="public",
        )

        def deliver(peer):
            follower = FediFollower.objects.create(
                actor=self.actor,
                remote_actor_id=f"https://drip.test/users/{peer.port}",
                inbox=peer.url("/inbox"),
                state=FediFollower.ACCEPTED,
            )
            with (
                patch.object(tasks.deliver_activity, "retry", side_effect=RuntimeError("again")),
                suppress(RuntimeError),
            ):
                tasks.deliver_activity(activity.id, follower.id)
            return follower

        follower, peak = self.peak_of(a_bomb_saying_over_there(), deliver)

        row = FediDelivery.objects.get(activity=activity, follower=follower)
        self.assertLess(peak, PEAK_ALLOWED)
        self.assertEqual((row.last_http_status, row.retry_count), (301, 1))
