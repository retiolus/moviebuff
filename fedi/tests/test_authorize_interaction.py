"""An account or a post on another server, opened here to follow or answer it."""

import uuid
from unittest.mock import patch
from urllib.parse import quote

from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse

from fedi.answers import writer_of
from fedi.models import FediRemoteActivity, FediRemoteActor, FediServer
from fedi.services.blocks import block
from fedi.services.domains import SUSPEND, block_domain
from fedi.services.remote_sync import record_remote_activity
from notifications.tests.harness import a_member
from users.invitations import via_token
from users.models import Restriction
from users.services_restrictions import restrict

PEER = "https://peer.example"
NOTE = f"{PEER}/users/bob/statuses/1"
BOB = {
    "id": f"{PEER}/users/bob",
    "type": "Person",
    "preferredUsername": "bob",
    "inbox": f"{PEER}/users/bob/inbox",
}


def a_note(note_id=NOTE):
    return {
        "id": note_id,
        "type": "Note",
        "attributedTo": BOB["id"],
        "content": "<p>Still the best paranoia movie.</p>",
        "to": ["https://www.w3.org/ns/activitystreams#Public"],
    }


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class AuthorizeInteractionTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.alice = a_member("alice")

    def setUp(self):
        self.client.force_login(self.alice)

    def open(self, uri, *, served=None, refetched=None):
        """Ask this server to open ``uri``; ``served`` is what is read at that address."""
        with (
            patch("fedi.services.links.fetch_ap_object", return_value=served) as fetched,
            patch("fedi.answers.fetch_ap_object", return_value=refetched) as fetched_again,
            patch("fedi.answers.fetch_actor", return_value=BOB),
            patch("fedi.tasks._queue"),
        ):
            response = self.client.get(reverse("authorize_interaction"), {"uri": uri})
        self.fetched = [
            call.args[0] for call in fetched.call_args_list + fetched_again.call_args_list
        ]
        return response

    def test_a_visitor_signs_in_first_and_comes_back(self):
        self.client.logout()

        response = self.open("acct:bob@peer.example")

        address = (
            f"{reverse('authorize_interaction')}?uri={quote('acct:bob@peer.example', safe='')}"
        )
        self.assertRedirects(
            response,
            f"{reverse('login')}?next={quote(address, safe='')}",
            fetch_redirect_response=False,
        )

    def test_an_account_is_opened_on_its_page_here(self):
        for uri, page in (
            ("acct:bob@peer.example", "/remote/peer.example/bob"),
            ("@bob@Peer.Example", "/remote/peer.example/bob"),
            ("acct:ALICE@example.com", "/users/alice"),
        ):
            with self.subTest(uri):
                self.assertRedirects(self.open(uri), page, fetch_redirect_response=False)

    def test_a_suspended_member_is_not_confirmed(self):
        restrict(a_member("carol"), restriction=Restriction.SUSPENDED)

        self.assertContains(self.open("acct:Carol@example.com"), "Nothing here answers that link")

    def test_a_post_read_from_its_server_is_kept_and_opened_for_the_member_alone(self):
        response = self.open(NOTE, served=a_note())

        row = FediRemoteActivity.objects.get(object_id=NOTE)
        self.assertRedirects(
            response, reverse("remote_note", args=[row.id]), fetch_redirect_response=False
        )
        self.assertEqual(self.fetched, [NOTE])
        # A stranger's word reaches no timeline, title or hashtag page.
        self.assertEqual((row.listed, row.about_a_title, row.hashtags), (False, False, ""))
        with patch("fedi.tasks._queue"):
            self.assertContains(self.client.get(response.url), "best paranoia movie")

    def test_a_post_held_and_kept_from_the_member_is_left_as_it_was(self):
        with patch("fedi.answers.fetch_actor", return_value=BOB):
            writer_of(BOB["id"])
        record_remote_activity(BOB["id"], a_note(), chase_answers=False)
        block(self.alice.fediactor, BOB["id"])

        response = self.open(NOTE, served=a_note())

        self.assertContains(response, "Nothing here answers that link")
        self.assertTrue(FediRemoteActivity.objects.get(object_id=NOTE).listed)

    def test_a_post_found_at_its_page_is_read_again_at_its_own_address(self):
        page = f"{PEER}/@bob/1"

        response = self.open(page, served=a_note(), refetched=a_note())

        row = FediRemoteActivity.objects.get(object_id=NOTE)
        self.assertRedirects(
            response, reverse("remote_note", args=[row.id]), fetch_redirect_response=False
        )
        self.assertEqual(self.fetched, [page, NOTE])

    def test_a_post_another_server_claims_or_one_of_ours_is_not_kept(self):
        ours = f"https://example.com/notes/{uuid.uuid4()}"
        for uri, claimed in (
            (f"{PEER}/@bob/1", "https://elsewhere.example/notes/1"),
            (NOTE, "https://www.peer.example/users/bob/statuses/1"),
            (ours, ours),
        ):
            with self.subTest(uri):
                note = a_note(claimed)
                # Each written by an account on the server it claims.
                note["attributedTo"] = {
                    ours: self.alice.fediactor.actor_id,
                    NOTE.replace("peer", "www.peer"): f"https://www.{PEER[8:]}/users/bob",
                }.get(claimed, BOB["id"])
                response = self.open(uri, served=note, refetched=note)

                self.assertContains(response, "Nothing here answers that link")
                self.assertFalse(FediRemoteActivity.objects.exists())
                self.assertFalse(FediRemoteActor.objects.exists())

    def test_what_names_nothing_is_said_so(self):
        self.assertContains(self.open(f"{PEER}/nothing"), "Nothing here answers that link")
        self.assertContains(self.open("https://peer.example:port/x"), "Nothing here answers")
        self.assertEqual(self.open("not an address").status_code, 404)
        self.assertFalse(FediRemoteActor.objects.exists())

    def test_webfinger_names_this_address_to_follow_from_here(self):
        finger = self.client.get(reverse("webfinger"), {"resource": "acct:alice@example.com"})

        links = {link["rel"]: link for link in finger.json()["links"]}
        self.assertEqual(
            links["http://ostatus.org/schema/1.0/subscribe"]["template"],
            "https://example.com/authorize_interaction?uri={uri}",
        )


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class AVisitorFollowsFromTheirServerTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.maya = a_member("maya")

    def setUp(self):
        # The visitor's budget of servers asked is counted in the cache.
        cache.clear()

    def sent_to(self, server, username="maya", *, runs="", **headers):
        """Follow ``username`` from ``server``; ``runs`` is what its NodeInfo would say."""

        def read(url, **kwargs):
            if url.endswith("/.well-known/nodeinfo"):
                host = url.split("/")[2]
                return {"links": [{"rel": "x/2.1", "href": f"https://{host}/nodeinfo/2.1"}]}
            return {"software": {"name": runs}}

        with patch("fedi.utils._dialled_document", side_effect=read) as asked:
            response = self.client.get(
                reverse("remote_follow", args=[username]), {"server": server}, headers=headers
            )
        self.asked = [call.args[0] for call in asked.call_args_list]
        return response

    def test_a_visitor_is_offered_to_follow_from_their_server_and_a_member_is_not(self):
        quiet = a_member("quiet")
        quiet.userprofile.fedi_enabled = False
        quiet.userprofile.save()
        form = f'action="{reverse("remote_follow", args=["maya"])}"'

        page = self.client.get("/users/maya")
        self.assertContains(page, form)
        self.assertContains(page, f"?via={quote(via_token(self.maya), safe='')}")
        self.assertNotContains(self.client.get("/users/quiet"), "remote-follow")
        self.client.force_login(a_member("ines"))
        self.assertNotContains(self.client.get("/users/maya"), form)

    def test_the_visitor_is_sent_to_their_server_with_the_account(self):
        there = "https://mastodon.social/authorize_interaction?uri=https%3A%2F%2Fexample.com%2Fusers%2Fmaya"
        for server in ("mastodon.social", " @me@Mastodon.Social ", "https://mastodon.social/@me"):
            with self.subTest(server):
                self.assertRedirects(self.sent_to(server), there, fetch_redirect_response=False)

    def test_a_server_met_here_is_sent_to_the_page_its_software_has(self):
        actor = "https%3A%2F%2Fexample.com%2Fusers%2Fmaya"
        for host, software, page in (
            ("pleroma.example", "akkoma", f"ostatus_subscribe?acct={actor}"),
            ("books.example", "bookwyrm", f"ostatus_subscribe?acct={actor}"),
            ("misskey.example", "Misskey", f"authorize-follow?acct={actor}"),
            ("films.example", "moviebuff", f"authorize_interaction?uri={actor}"),
            ("neodb.example", "neodb", "search?q=%40maya%40example.com"),
        ):
            with self.subTest(software):
                FediServer.objects.create(host=host, software=software)
                self.assertRedirects(
                    self.sent_to(host), f"https://{host}/{page}", fetch_redirect_response=False
                )

    def test_a_server_never_met_is_asked_what_it_runs_only_from_this_page_and_in_budget(self):
        actor = "https%3A%2F%2Fexample.com%2Fusers%2Fmaya"
        response = self.sent_to("books.example", runs="BookWyrm")
        self.assertRedirects(
            response,
            f"https://books.example/ostatus_subscribe?acct={actor}",
            fetch_redirect_response=False,
        )
        self.assertEqual(len(self.asked), 2)
        self.sent_to("books.example", runs="BookWyrm")
        self.assertEqual(self.asked, [], "kept a day")
        # What it said is not written down: nobody can fill the list of servers by asking.
        self.assertFalse(FediServer.objects.filter(host="books.example").exists())

        FediServer.objects.create(host="known.example", software="mastodon")
        self.sent_to("known.example", runs="akkoma")
        self.assertEqual(self.asked, [])

        mastodon = f"https://other.example/authorize_interaction?uri={actor}"
        self.assertRedirects(
            self.sent_to("other.example", runs="akkoma", sec_fetch_site="cross-site"),
            mastodon,
            fetch_redirect_response=False,
        )
        self.assertEqual(self.asked, [], "a page elsewhere makes nothing be asked")
        with patch("fedi.views_interactions.within_budget", return_value=False):
            self.assertRedirects(
                self.sent_to("other.example", runs="akkoma"),
                mastodon,
                fetch_redirect_response=False,
            )
        self.assertEqual(self.asked, [])

    def test_its_nodeinfo_is_read_on_that_server_alone(self):
        def read(url, **kwargs):
            return {"links": [{"rel": "x/2.1", "href": "https://elsewhere.example/nodeinfo"}]}

        with patch("fedi.utils._dialled_document", side_effect=read) as asked:
            response = self.client.get(
                reverse("remote_follow", args=["maya"]), {"server": "odd.example"}
            )
        self.assertEqual(asked.call_count, 1)
        self.assertIn("/authorize_interaction?", response.url)

    def test_what_names_no_server_brings_them_back_and_this_one_signs_them_in(self):
        for server in ("", "not a server", "localhost", "127.0.0.1", "10.0.0.10", "https://[x"):
            with self.subTest(server):
                self.assertRedirects(
                    self.sent_to(server), "/users/maya", fetch_redirect_response=False
                )
        response = self.sent_to("example.com")
        self.assertRedirects(
            response, f"{reverse('login')}?next=%2Fusers%2Fmaya", fetch_redirect_response=False
        )

    def test_nobody_is_sent_to_follow_a_hidden_member_nor_from_a_suspended_server(self):
        block_domain(domain="kept.example", severity=SUSPEND)
        self.assertRedirects(
            self.sent_to("kept.example"), "/users/maya", fetch_redirect_response=False
        )
        self.assertEqual(self.asked, [])

        restrict(self.maya, restriction=Restriction.SUSPENDED)
        self.assertEqual(self.sent_to("mastodon.social").status_code, 404)
