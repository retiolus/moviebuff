"""An address out of a payload is fetched under the same bounds a signer's is.

Notes and the collections hanging off them redirect exactly as actors do — on a
catalogue instance, every one of them answers the address written without the
slash on the end that way — so the walk to a document is the same walk, and so
are the refusals along it.
"""

from unittest.mock import patch

from django.test import TestCase, override_settings

from fedi.tests.fakes import a_redirect_to, actor_response, resolving_publicly
from fedi.utils import fetch_ap_object

NOTE = "https://peer.example/notes/1"


@override_settings(ACTIVITYPUB_DOMAIN="https://example.com")
class FetchObjectBoundsTests(TestCase):
    def test_a_note_one_door_along_is_still_read(self):
        moved = f"{NOTE}/"
        with resolving_publicly(), patch("fedi.utils.requests.get") as get:
            get.side_effect = [
                a_redirect_to("/notes/1/"),
                actor_response({"id": moved, "type": "Note"}),
            ]

            self.assertEqual(fetch_ap_object(NOTE)["id"], moved)

        self.assertEqual(get.call_args_list[1].args[0], moved)

    def test_a_redirect_onto_another_host_gives_nothing(self):
        with resolving_publicly(), patch("fedi.utils.requests.get") as get:
            get.side_effect = [
                a_redirect_to("https://elsewhere.example/notes/1"),
                actor_response({"id": NOTE, "type": "Note"}),
            ]

            self.assertIsNone(fetch_ap_object(NOTE))
            self.assertEqual(get.call_count, 1, "the second host was dialled")

    def test_a_chain_that_never_arrives_gives_nothing(self):
        with resolving_publicly(), patch("fedi.utils.requests.get") as get:
            get.side_effect = [a_redirect_to(f"/notes/1/{n}") for n in range(10)]

            self.assertIsNone(fetch_ap_object(NOTE))
