"""Every fetch of ours is signed: by the server's own actor, unless a member's key is given.

The server's actor is an ``Application`` at ``/actor``, found by WebFinger under
the domain's own name, and its key is what a peer checks our fetches against.
"""

import base64
from unittest.mock import Mock, patch

from cryptography.hazmat.primitives.serialization import load_pem_public_key
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone

from fedi.audience import as_fetched, audience_of
from fedi.checks import no_member_named_after_the_server
from fedi.models import FediInstanceActor, FediReply
from fedi.services.collections import fetch_page
from fedi.services.refresher import refresh_reply
from fedi.tests.fakes import A_PUBLIC_ADDRESS, actor_response
from fedi.utils import (
    fetch_ap_object,
    key_signed,
    parse_signature_header,
    signed_get,
    webfinger_document,
)

PEER = "https://peer.example/users/bob/outbox?page=2"


def answered(status=200):
    response = Mock()
    response.status_code = status
    return response


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
    FEDI_SIGNED_FETCH_ENABLED=True,
)
class SignedFetchTests(TestCase):
    def signed_string(self, headers, target):
        return f"(request-target): get {target}\nhost: peer.example\ndate: {headers['Date']}"

    @patch("fedi.utils.requests.get", return_value=answered())
    def test_a_fetch_is_signed_by_the_server_over_where_it_goes_and_when(self, sent):
        response = signed_get(PEER, headers={"Accept": "application/activity+json"})

        headers = sent.call_args.kwargs["headers"]
        params = parse_signature_header(headers["Signature"])
        server = FediInstanceActor.current()
        self.assertEqual(params["keyId"], f"{server.actor_id}#main-key")
        self.assertEqual(params["headers"], "(request-target) host date")
        signature = base64.b64decode(params["signature"])
        self.assertTrue(
            key_signed(
                server.public_key_pem,
                signature,
                [self.signed_string(headers, "/users/bob/outbox?page=2")],
            )
        )
        self.assertEqual(headers["Accept"], "application/activity+json")
        self.assertEqual(response.signed_by, server.actor_id)

    @patch("fedi.utils.requests.get", side_effect=[answered(401), answered()])
    def test_a_peer_that_reads_the_path_alone_is_asked_again_without_the_query(self, sent):
        signed_get(PEER)

        retried = sent.call_args_list[1].kwargs["headers"]
        signature = base64.b64decode(parse_signature_header(retried["Signature"])["signature"])
        self.assertTrue(
            key_signed(
                FediInstanceActor.current().public_key_pem,
                signature,
                [self.signed_string(retried, "/users/bob/outbox")],
            )
        )

    @patch("fedi.utils.requests.get", return_value=answered())
    def test_a_member_s_key_signs_when_it_is_given(self, sent):
        member = get_user_model().objects.create_user(username="alice", password="pwd").fediactor

        response = signed_get(PEER, signer=member)

        params = parse_signature_header(sent.call_args.kwargs["headers"]["Signature"])
        self.assertEqual(params["keyId"], f"{member.actor_id}#main-key")
        self.assertEqual(response.signed_by, member.actor_id)

    @override_settings(FEDI_SIGNED_FETCH_ENABLED=False)
    @patch("fedi.utils.requests.get", return_value=answered())
    def test_switched_off_nothing_is_signed(self, sent):
        response = signed_get(PEER)

        self.assertNotIn("Signature", sent.call_args.kwargs["headers"])
        self.assertIsNone(response.signed_by)

    def test_webfinger_is_asked_unsigned(self):
        with (
            patch("fedi.utils.checked_addresses", return_value=[A_PUBLIC_ADDRESS]),
            patch("fedi.utils.dialling.get", return_value=answered(404)) as sent,
        ):
            webfinger_document("peer.example", "acct:bob@peer.example")

        self.assertNotIn("Signature", sent.call_args.kwargs["headers"])

    def test_a_post_handed_to_a_signed_fetch_naming_nobody_was_for_the_signer(self):
        post = {"id": "https://peer.example/notes/1", "attributedTo": "https://peer.example/u"}
        server = FediInstanceActor.current().actor_id

        self.assertEqual(audience_of(as_fetched(post, server)), "direct")
        self.assertEqual(audience_of(as_fetched(post, None)), "public")
        work = {"id": "https://peer.example/movie/1", "type": "Movie"}
        self.assertEqual(as_fetched(work, server), work)

    def bare_post(self):
        return {
            "id": "https://peer.example/notes/1",
            "type": "Note",
            "attributedTo": "https://peer.example/users/bob",
        }

    def test_a_post_or_a_page_read_naming_nobody_is_read_as_the_signer_s(self):
        server = FediInstanceActor.current().actor_id
        served = actor_response(self.bare_post())
        served.headers = {"Content-Type": "application/activity+json"}
        page = actor_response({"orderedItems": [self.bare_post()]})
        page.headers = {"Content-Type": "application/activity+json"}
        with (
            patch("fedi.utils.checked_addresses", return_value=[A_PUBLIC_ADDRESS]),
            patch("fedi.services.collections.checked_addresses", return_value=[A_PUBLIC_ADDRESS]),
            patch("fedi.utils.dialling.get", side_effect=[served, page]),
        ):
            fetched = fetch_ap_object("https://peer.example/notes/1")
            page = fetch_page(
                "https://peer.example/users/bob/outbox?page=1",
                reference_uri="https://peer.example/users/bob",
            )

        for post in (fetched, page["orderedItems"][0]):
            self.assertEqual(post["bto"], [server])


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class TheServersOwnActorTests(TestCase):
    def test_it_is_an_application_with_a_key_of_its_own(self):
        document = self.client.get("/actor").json()

        server = FediInstanceActor.current()
        self.assertEqual(document["type"], "Application")
        self.assertEqual(document["id"], "https://example.com/actor")
        self.assertEqual(document["preferredUsername"], "example.com")
        self.assertEqual(document["inbox"], "https://example.com/inbox")
        self.assertEqual(document["publicKey"]["id"], "https://example.com/actor#main-key")
        self.assertEqual(document["publicKey"]["owner"], document["id"])
        load_pem_public_key(document["publicKey"]["publicKeyPem"].encode())
        self.assertEqual(document["publicKey"]["publicKeyPem"], server.public_key_pem)

    def test_its_outbox_holds_nothing(self):
        outbox = self.client.get("/actor/outbox").json()

        self.assertEqual(outbox["totalItems"], 0)

    def test_webfinger_finds_it_by_the_domain_s_name_and_by_its_address(self):
        for resource in ("acct:example.com@example.com", "https://example.com/actor"):
            with self.subTest(resource=resource):
                answer = self.client.get("/.well-known/webfinger", {"resource": resource}).json()

                self.assertEqual(answer["links"][0]["href"], "https://example.com/actor")

    def test_a_server_whose_account_already_has_it_does_not_go_live(self):
        self.assertEqual(no_member_named_after_the_server(None), [])

        get_user_model().objects.create_user(username="Example.com", password="pwd")

        self.assertEqual(
            [error.id for error in no_member_named_after_the_server(None)], ["fedi.E001"]
        )


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
    FEDI_SIGNED_FETCH_ENABLED=True,
)
class ARefreshedAnswerTests(TestCase):
    def test_an_answer_read_again_bare_keeps_the_audience_it_came_with(self):
        answer = FediReply.objects.create(
            parent_note_id="https://example.com/notes/1",
            ap_id="https://peer.example/notes/2",
            author_actor_id="https://peer.example/users/bob",
            content_html="<p>First</p>",
            published=timezone.now(),
            raw={
                "id": "https://peer.example/notes/2",
                "content": "<p>First</p>",
                "to": ["https://www.w3.org/ns/activitystreams#Public"],
            },
        )
        edited = {
            "id": answer.ap_id,
            "type": "Note",
            "attributedTo": answer.author_actor_id,
            "content": "<p>Edited</p>",
        }
        served = actor_response(edited)
        served.headers = {}
        with (
            patch("fedi.services.refresher.checked_addresses", return_value=[A_PUBLIC_ADDRESS]),
            patch("fedi.utils.dialling.get", return_value=served),
        ):
            refresh_reply(answer.ap_id)

        answer.refresh_from_db()
        self.assertEqual(answer.audience, "public")
