"""An address out of a payload is fetched under the same bounds a signer's is.

Notes and the collections hanging off them redirect exactly as actors do — on a
catalogue instance, every one of them answers the address written without the
slash on the end that way — so the walk to a document is the same walk, and so
are the refusals along it.
"""

import time
from unittest.mock import patch

from django.test import TestCase, override_settings

from fedi.tests.fakes import (
    Dripping,
    HeaderDrip,
    a_redirect_to,
    actor_response,
    resolving_publicly,
    streamed_answer,
)
from fedi.utils import HttpSignatureError, fetch_actor, fetch_ap_object

NOTE = "https://peer.example/notes/1"


@override_settings(ACTIVITYPUB_DOMAIN="https://example.com")
class FetchObjectBoundsTests(TestCase):
    def test_a_note_one_door_along_is_still_read(self):
        moved = f"{NOTE}/"
        with resolving_publicly(), patch("fedi.utils.dialling.get") as get:
            get.side_effect = [
                a_redirect_to("/notes/1/"),
                actor_response({"id": moved, "type": "Note"}),
            ]

            self.assertEqual(fetch_ap_object(NOTE)["id"], moved)

        self.assertEqual(get.call_args_list[1].args[0], moved)

    def test_a_document_nested_past_what_json_can_read_gives_nothing(self):
        with (
            resolving_publicly(),
            patch("fedi.utils.dialling.get", return_value=streamed_answer(b"[" * 20_000)),
        ):
            self.assertIsNone(fetch_ap_object(NOTE))

    def test_an_actor_nested_past_what_json_can_read_is_unreadable(self):
        with (
            resolving_publicly(),
            patch("fedi.utils.dialling.get", return_value=streamed_answer(b"[" * 20_000)),
            self.assertRaises(HttpSignatureError),
        ):
            fetch_actor("https://peer.example/users/bob")

    def test_a_redirect_onto_another_host_gives_nothing(self):
        with resolving_publicly(), patch("fedi.utils.dialling.get") as get:
            get.side_effect = [
                a_redirect_to("https://elsewhere.example/notes/1"),
                actor_response({"id": NOTE, "type": "Note"}),
            ]

            self.assertIsNone(fetch_ap_object(NOTE))
            self.assertEqual(get.call_count, 1, "the second host was dialled")

    def test_a_chain_that_never_arrives_gives_nothing(self):
        with resolving_publicly(), patch("fedi.utils.dialling.get") as get:
            get.side_effect = [a_redirect_to(f"/notes/1/{n}") for n in range(10)]

            self.assertIsNone(fetch_ap_object(NOTE))

    def test_a_document_sent_a_little_at_a_time_is_given_up(self):
        clock = Dripping.clock()
        answer = actor_response({"id": NOTE, "type": "Note"})
        answer.raw = Dripping(answer.raw, clock)

        with (
            resolving_publicly(),
            patch("fedi.utils.dialling.get", return_value=answer),
            patch("fedi.utils.time", monotonic=clock),
        ):
            self.assertIsNone(fetch_ap_object(NOTE))

    @override_settings(FEDI_SIGNED_FETCH_ENABLED=False)
    def test_a_document_whose_headers_drip_is_given_up_with_its_deadline(self):
        with (
            HeaderDrip(seconds=4, body=b'{"id": "x", "type": "Note"}') as peer,
            patch("fedi.utils.checked_addresses", return_value=["127.0.0.1"]),
            patch("fedi.utils.FETCH_TIMEOUT_S", 0.5),
            patch("fedi.utils.FETCH_BODY_SECONDS", 0.5),
        ):
            started = time.monotonic()
            self.assertIsNone(fetch_ap_object(peer.url("/notes/1")))

        self.assertLess(time.monotonic() - started, 3)
