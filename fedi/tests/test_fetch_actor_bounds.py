"""The address of a signer comes out of a header, so fetching it is bounded."""

import io
import json
import socket
from unittest.mock import Mock, patch

import requests
import urllib3
from django.core.cache import cache
from django.test import TestCase, override_settings

from fedi.tests.fakes import ServedBody, a_redirect_to, actor_response, resolving_publicly
from fedi.utils import (
    FETCH_MAX_BYTES,
    MAX_REDIRECTS,
    HttpSignatureError,
    cached_actor,
    fetch_actor,
)

PEER = "https://peer.example/users/bob"


@override_settings(ACTIVITYPUB_DOMAIN="https://example.com")
class FetchActorBoundsTests(TestCase):
    def resolving_to(self, address):
        return patch(
            "fedi.utils.socket.getaddrinfo",
            return_value=[(socket.AF_INET, None, None, "", (address, 443))],
        )

    def test_a_public_peer_is_read(self):
        with resolving_publicly(), patch("fedi.utils.dialling.get") as get:
            get.return_value = actor_response(
                {"id": PEER, "type": "Person", "inbox": f"{PEER}/inbox"}
            )

            self.assertEqual(fetch_actor(PEER)["inbox"], f"{PEER}/inbox")

    def test_an_address_that_is_not_public_is_never_dialled(self):
        # Our own network, and the address a cloud host answers its own credentials on.
        for address in ("127.0.0.1", "169.254.169.254"):
            with (
                self.subTest(address=address),
                self.resolving_to(address),
                patch("fedi.utils.dialling.get") as get,
            ):
                with self.assertRaises(HttpSignatureError):
                    fetch_actor(PEER)

                get.assert_not_called()

    def test_plain_http_is_never_dialled(self):
        with resolving_publicly(), patch("fedi.utils.dialling.get") as get:
            with self.assertRaises(HttpSignatureError):
                fetch_actor("http://peer.example/users/bob")

            get.assert_not_called()

    def test_a_peer_that_answers_one_door_along_is_still_read(self):
        # Every server built on Django answers the address without the trailing slash this way,
        # most of the catalogue instances included.
        moved = f"{PEER}/"
        with resolving_publicly(), patch("fedi.utils.dialling.get") as get:
            get.side_effect = [
                a_redirect_to("/users/bob/"),
                actor_response({"id": moved, "type": "Person", "inbox": f"{moved}inbox"}),
            ]

            self.assertEqual(fetch_actor(PEER)["inbox"], f"{moved}inbox")

        self.assertEqual(get.call_args_list[1].args[0], moved)
        # Each hop is dialled on its own, never handed to the library: nothing
        # else re-checks the address, and the signature is built per address.
        self.assertFalse(get.call_args.kwargs["allow_redirects"])

    def test_a_redirect_onto_another_host_is_refused(self):
        with resolving_publicly(), patch("fedi.utils.dialling.get") as get:
            get.side_effect = [
                a_redirect_to("https://elsewhere.example/users/bob"),
                actor_response({"id": PEER, "type": "Person", "inbox": f"{PEER}/inbox"}),
            ]

            with self.assertRaises(HttpSignatureError):
                fetch_actor(PEER)

            self.assertEqual(get.call_count, 1, "the second host was dialled")

    def test_a_redirect_that_leaves_https_is_refused(self):
        with resolving_publicly(), patch("fedi.utils.dialling.get") as get:
            get.side_effect = [
                a_redirect_to("http://peer.example/users/bob/"),
                actor_response({"id": PEER, "type": "Person"}),
            ]

            with self.assertRaises(HttpSignatureError):
                fetch_actor(PEER)

            self.assertEqual(get.call_count, 1)

    def test_a_chain_that_never_arrives_is_cut_off(self):
        with resolving_publicly(), patch("fedi.utils.dialling.get") as get:
            get.side_effect = [a_redirect_to(f"/users/bob/{n}") for n in range(10)]

            with self.assertRaises(HttpSignatureError):
                fetch_actor(PEER)

            self.assertLessEqual(get.call_count, MAX_REDIRECTS + 1)

    def test_a_redirect_that_comes_back_where_it_started_is_cut_off(self):
        with resolving_publicly(), patch("fedi.utils.dialling.get") as get:
            get.side_effect = [
                a_redirect_to("/users/bob/"),
                a_redirect_to("/users/bob"),
                actor_response({"id": PEER, "type": "Person"}),
            ]

            with self.assertRaises(HttpSignatureError):
                fetch_actor(PEER)

            self.assertEqual(get.call_count, 2)

    def test_an_answer_that_never_ends_is_cut_off(self):
        endless = Mock()
        endless.status_code = 200
        endless.headers = {"Content-Type": "application/activity+json"}
        endless.raise_for_status.return_value = None
        endless.raw = ServedBody(b"x" * (FETCH_MAX_BYTES * 2))
        with resolving_publicly(), patch("fedi.utils.dialling.get") as get:
            get.return_value = endless

            with self.assertRaises(HttpSignatureError):
                fetch_actor(PEER)

    def test_an_answer_that_is_not_an_actor_is_refused(self):
        with resolving_publicly(), patch("fedi.utils.dialling.get") as get:
            get.return_value = actor_response(["not", "an", "actor"])

            with self.assertRaises(HttpSignatureError):
                fetch_actor(PEER)

    def served_as(self, content_type, document):
        response = actor_response(document)
        response.headers = {"Content-Type": content_type}
        return response

    def test_an_actor_served_as_activitystreams_is_read(self):
        actor = {"id": PEER, "type": "Service", "inbox": f"{PEER}/inbox"}
        for content_type in (
            "application/activity+json; charset=utf-8",
            'application/ld+json; profile="https://www.w3.org/ns/activitystreams"',
        ):
            with (
                self.subTest(content_type=content_type),
                resolving_publicly(),
                patch("fedi.utils.dialling.get") as get,
            ):
                get.return_value = self.served_as(content_type, actor)

                self.assertEqual(fetch_actor(PEER)["inbox"], f"{PEER}/inbox")

    def test_json_not_served_as_activitystreams_does_not_speak_for_its_host(self):
        # What a server hands back for a file one of its users uploaded.
        actor = {"id": PEER, "type": "Person", "inbox": f"{PEER}/inbox"}
        for content_type in ("application/json", "application/ld+json", "text/plain", ""):
            with (
                self.subTest(content_type=content_type),
                resolving_publicly(),
                patch("fedi.utils.dialling.get") as get,
            ):
                get.return_value = self.served_as(content_type, actor)

                with self.assertRaises(HttpSignatureError):
                    fetch_actor(PEER)

                self.assertEqual(get.return_value.raw.read1(), json.dumps(actor).encode())

    def test_a_document_that_is_not_an_actor_does_not_speak_for_its_host(self):
        for kind in ("Note", "Key", None, ["Note", "Image"]):
            document = {"id": PEER, "inbox": f"{PEER}/inbox"}
            if kind is not None:
                document["type"] = kind
            with (
                self.subTest(kind=kind),
                resolving_publicly(),
                patch("fedi.utils.dialling.get") as get,
            ):
                get.return_value = actor_response(document)

                with self.assertRaises(HttpSignatureError):
                    fetch_actor(PEER)

    def test_an_actor_that_says_it_is_more_than_one_thing_is_still_read(self):
        actor = {"id": PEER, "type": ["Person", "https://example.org/ns#Critic"]}
        with resolving_publicly(), patch("fedi.utils.dialling.get") as get:
            get.return_value = actor_response(actor)

            self.assertEqual(fetch_actor(PEER)["id"], PEER)


def answering(status):
    """Return a server's answer with ``status`` and no document."""
    response = requests.Response()
    response.status_code, response.url, response.raw = status, PEER, io.BytesIO()
    return response


@override_settings(ACTIVITYPUB_DOMAIN="https://example.com")
class FetchActorFailureTests(TestCase):
    """Whether a failed read of a signer may succeed later decides whether a delivery waits."""

    def setUp(self):
        cache.clear()

    def failure(self, *, answer=None, raised=None):
        with resolving_publicly(), patch("fedi.utils.dialling.get") as get:
            get.return_value, get.side_effect = answer, raised
            with self.assertRaises(HttpSignatureError) as failed:
                fetch_actor(PEER)
        return failed.exception

    def test_a_server_failing_or_asking_to_wait_may_answer_later(self):
        for status in (401, 408, 429, 500, 502, 503, 520):
            with self.subTest(status=status):
                cache.clear()
                self.assertTrue(self.failure(answer=answering(status)).temporary)

    def test_a_server_saying_no_has_answered(self):
        for status in (400, 403, 404, 410, 501):
            with self.subTest(status=status):
                self.assertFalse(self.failure(answer=answering(status)).temporary)

    def test_no_answer_at_all_may_come_later(self):
        for raised in (
            requests.ConnectTimeout("slow"),
            requests.ReadTimeout("slow"),
            requests.exceptions.SSLError("certificate"),
            requests.ConnectionError("refused"),
            requests.exceptions.ChunkedEncodingError("cut"),
        ):
            with self.subTest(raised=type(raised).__name__):
                cache.clear()
                self.assertTrue(self.failure(raised=raised).temporary)

    def test_a_resolver_that_cannot_say_now_may_say_later(self):
        for errno, temporary in ((socket.EAI_AGAIN, True), (socket.EAI_NONAME, False)):
            cache.clear()
            with (
                self.subTest(errno=errno),
                patch("fedi.utils.socket.getaddrinfo", side_effect=socket.gaierror(errno, "dns")),
                self.assertRaises(HttpSignatureError) as failed,
            ):
                fetch_actor(PEER)

            self.assertEqual(failed.exception.temporary, temporary)

    def test_what_comes_back_is_judged_as_it_is(self):
        for answer in (
            a_redirect_to("https://elsewhere.example/users/bob"),
            actor_response({"id": PEER, "type": "Note"}),
        ):
            with self.subTest(answer=answer.status_code):
                self.assertFalse(self.failure(answer=answer).temporary)

    def test_a_server_that_did_not_answer_is_left_alone_a_while(self):
        for failed_with in (
            {"raised": requests.ConnectTimeout("slow")},
            {"answer": answering(503)},
            {"answer": answering(429)},
        ):
            with self.subTest(failed_with=failed_with):
                cache.clear()
                self.failure(**failed_with)

                with resolving_publicly(), patch("fedi.utils.dialling.get") as get:
                    with self.assertRaises(HttpSignatureError) as failed:
                        cached_actor(PEER)

                self.assertTrue(failed.exception.temporary)
                get.assert_not_called()

    def test_one_address_failing_does_not_put_its_server_aside(self):
        # A keyId is a stranger's header: any path of a server can be named to answer 401 or 500.
        for status in (401, 408, 500):
            with self.subTest(status=status):
                cache.clear()
                self.failure(answer=answering(status))

                with resolving_publicly(), patch("fedi.utils.dialling.get") as get:
                    get.return_value = actor_response({"id": PEER, "type": "Person"})
                    cached_actor(PEER)

                get.assert_called_once()

    def test_an_answer_cut_off_midway_may_come_whole_later(self):
        body = Mock()
        body.read1.side_effect = urllib3.exceptions.ProtocolError("reset")
        cut = actor_response({"id": PEER, "type": "Person"})
        cut.raw = body

        self.assertTrue(self.failure(answer=cut).temporary)
