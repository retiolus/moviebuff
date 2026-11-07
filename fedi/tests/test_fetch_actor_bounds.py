"""The address of a signer comes out of a header, so fetching it is bounded.

What answers there speaks for its host, so it has to be served as an actor too.
"""

import json
import socket
from unittest.mock import Mock, patch

from django.test import TestCase, override_settings

from fedi.tests.fakes import ServedBody, a_redirect_to, actor_response, resolving_publicly
from fedi.utils import FETCH_MAX_BYTES, MAX_REDIRECTS, HttpSignatureError, fetch_actor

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

    def test_our_own_network_is_never_dialled(self):
        with self.resolving_to("127.0.0.1"), patch("fedi.utils.dialling.get") as get:
            with self.assertRaises(HttpSignatureError):
                fetch_actor(PEER)

            get.assert_not_called()

    def test_a_link_local_address_is_never_dialled(self):
        # The address a cloud host answers its own credentials on.
        with (
            self.resolving_to("169.254.169.254"),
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
        # Every server built on Django answers the address without the trailing
        # slash this way, which is most of the catalogue instances there are.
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
