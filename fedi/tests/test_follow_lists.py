"""A member must be able to see who they follow, and who follows them."""

import re
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from fedi.models import FediFollower, FediFollowing, FediRemoteActor, FediRemoteState
from fedi.selectors import panel_id_for
from fedi.services.refresher import refresh_actor

CHARLIE = "https://remote.example/users/charlie"
DANA = "https://remote.example/users/dana"
ELLEN = "https://films.example/users/ellen"
NUMBERED = "https://toot.example/ap/users/117118364126089957"


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class FollowListTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.alice = User.objects.create_user(username="alice", password="pwd")
        cls.bob = User.objects.create_user(username="bob", password="pwd")
        for user in (cls.alice, cls.bob):
            profile = user.userprofile
            profile.fedi_enabled = True
            profile.save()
        cls.actor = cls.alice.fediactor
        FediRemoteActor.objects.create(
            id=CHARLIE,
            username="charlie",
            display_name="Charlie Chaplin",
            host="remote.example",
        )
        cls.following_url = reverse("following", args=["alice"])
        cls.followers_url = reverse("followers", args=["alice"])

    def _follows(self, actor_id, state=FediFollowing.ACCEPTED):
        return FediFollowing.objects.create(
            actor=self.actor,
            remote_actor_id=actor_id,
            state=state,
            follow_ap_id="https://example.com/users/alice/follows/1",
        )

    def _followed_by(self, actor_id, **kwargs):
        return FediFollower.objects.create(
            actor=self.actor,
            remote_actor_id=actor_id,
            inbox=f"{actor_id}/inbox",
            state=FediFollower.ACCEPTED,
            **kwargs,
        )

    # --- content negotiation -------------------------------------------------

    def test_a_peer_still_gets_the_activitypub_collection(self):
        self._follows(CHARLIE)
        resp = self.client.get(self.following_url, HTTP_ACCEPT="application/activity+json")
        self.assertEqual(resp["Content-Type"], "application/activity+json")
        self.assertEqual(resp.json()["totalItems"], 1)

    def test_a_browser_gets_a_readable_page(self):
        self._follows(CHARLIE)
        resp = self.client.get(self.following_url)
        self.assertEqual(resp.status_code, 200)
        self.assertTemplateUsed(resp, "fedi/follow_list.html")
        self.assertContains(resp, "Charlie Chaplin")
        self.assertContains(resp, "@charlie@remote.example")
        # No picture, on a server that is not MovieBuff: the Fediverse's mark
        # stands in, and the row keeps its shape all the same.
        self.assertContains(resp, 'src="/static/img/avatar-fediverse.svg"')

    def test_an_account_of_another_moviebuff_without_a_picture_wears_its_mark(self):
        # A face of her own, so the mark can only be the one on the row.
        self.alice.userprofile.avatar_url = "https://example.com/alice.png"
        self.alice.userprofile.save()
        FediRemoteActor.objects.create(
            id=ELLEN, username="ellen", host="films.example", is_moviebuff=True
        )
        self._follows(ELLEN)
        self._follows(CHARLIE)

        resp = self.client.get(self.following_url)

        self.assertContains(resp, 'src="/static/img/avatar-default.png"', count=1)
        self.assertContains(resp, 'src="/static/img/avatar-fediverse.svg"', count=1)

    # --- what each list holds ------------------------------------------------

    def test_the_followers_page_names_the_accounts_that_subscribed(self):
        self._followed_by(CHARLIE, display_name="Charlie Chaplin")
        resp = self.client.get(self.followers_url)
        self.assertContains(resp, "Charlie Chaplin")

    def test_a_local_account_is_linked_to_its_profile(self):
        self.bob.userprofile.display_name = "Bob Dylan"
        self.bob.userprofile.save()
        self._follows(self.bob.fediactor.actor_id)
        resp = self.client.get(self.following_url)
        self.assertContains(resp, reverse("actor", args=["bob"]))
        # The name they chose, over the handle, as on their own page.
        self.assertContains(resp, "Bob Dylan")
        self.assertContains(resp, "@bob")

    def test_an_account_never_looked_up_is_named_from_its_address(self):
        self._follows("https://elsewhere.example/users/erin")
        resp = self.client.get(self.following_url)
        self.assertContains(resp, "@erin@elsewhere.example")

    def test_an_address_ending_in_a_number_gives_no_name_to_link(self):
        self._followed_by(NUMBERED)
        resp = self.client.get(self.followers_url)
        self.assertNotContains(resp, "@117118364126089957")
        self.assertNotContains(resp, reverse("remote_profile", args=["toot.example", "117118"]))
        self.assertNotContains(resp, "/remote/toot.example/")
        self.assertContains(resp, "Unknown account")
        self.assertContains(resp, ">toot.example</span>")

    def test_a_member_has_the_accounts_never_looked_up_read_again(self):
        self._followed_by(NUMBERED)
        self._followed_by(CHARLIE)
        self.client.force_login(self.bob)
        with patch("fedi.views.schedule_revalidation") as schedule:
            self.client.get(self.followers_url)
        self.assertEqual(list(schedule.call_args.args[0]), [(NUMBERED, FediRemoteState.ACTOR)])

    def test_an_account_is_asked_after_only_once(self):
        self._followed_by(NUMBERED)
        self.client.force_login(self.bob)
        self.client.get(self.followers_url)
        with patch("fedi.views.schedule_revalidation") as schedule:
            self.client.get(self.followers_url)
        self.assertEqual(list(schedule.call_args.args[0]), [])

    def test_a_visitor_has_nothing_read_again(self):
        self._followed_by(NUMBERED)
        with patch("fedi.views.schedule_revalidation") as schedule:
            self.client.get(self.followers_url)
        schedule.assert_not_called()

    def test_reading_a_follower_again_names_it_on_the_list(self):
        self._followed_by(NUMBERED)
        document = {
            "id": NUMBERED,
            "type": "Person",
            "preferredUsername": "gwen",
            "name": "Gwen",
            "inbox": f"{NUMBERED}/inbox",
        }
        with patch("fedi.services.refresher._http_get_ap", return_value=(200, document, None)):
            refresh_actor(NUMBERED)
        resp = self.client.get(self.followers_url)
        self.assertContains(resp, "@gwen@toot.example")
        self.assertContains(resp, reverse("remote_profile", args=["toot.example", "gwen"]))

    # --- a request nobody answered is nobody else's business -----------------

    def test_a_pending_request_is_shown_to_the_member_who_made_it(self):
        self._follows(CHARLIE, state=FediFollowing.PENDING)
        self.client.force_login(self.alice)
        resp = self.client.get(self.following_url)
        self.assertContains(resp, "Charlie Chaplin")
        self.assertContains(resp, "Follow requested")

    def test_a_pending_request_is_hidden_from_everybody_else(self):
        self._follows(CHARLIE, state=FediFollowing.PENDING)
        self.client.force_login(self.bob)
        resp = self.client.get(self.following_url)
        self.assertNotContains(resp, "Charlie Chaplin")

    # --- acting on a row -----------------------------------------------------

    def test_an_account_can_be_unfollowed_from_the_list(self):
        self._follows(CHARLIE)
        self.client.force_login(self.alice)
        resp = self.client.get(self.following_url)
        self.assertContains(resp, reverse("unfollow_remote", args=["remote.example", "charlie"]))

        with (
            patch("fedi.tasks.send_undo_follow.delay"),
            self.captureOnCommitCallbacks(execute=True),
        ):
            done = self.client.post(
                reverse("unfollow_remote", args=["remote.example", "charlie"]),
                {"next": self.following_url},
            )
        self.assertRedirects(done, self.following_url)
        self.assertFalse(
            FediFollowing.objects.filter(actor=self.actor, remote_actor_id=CHARLIE).exists()
        )

    def test_a_member_is_offered_no_button_against_themselves(self):
        self._followed_by(self.bob.fediactor.actor_id)
        self.client.force_login(self.bob)
        resp = self.client.get(self.followers_url)
        self.assertContains(resp, "@bob")
        # Bob is the only row, so no panel at all means none against himself.
        self.assertNotContains(resp, "follow-panel")

    def test_each_row_carries_a_button_of_its_own(self):
        self._follows(CHARLIE)
        self._follows(DANA)
        self.client.force_login(self.alice)
        resp = self.client.get(self.following_url)
        body = resp.content.decode()
        self.assertIn(f'id="{panel_id_for(CHARLIE)}"', body)
        self.assertIn(f'id="{panel_id_for(DANA)}"', body)

    def test_the_list_does_not_poll_once_per_pending_row(self):
        self._follows(CHARLIE, state=FediFollowing.PENDING)
        self._follows(DANA, state=FediFollowing.PENDING)
        self.client.force_login(self.alice)
        resp = self.client.get(self.following_url)
        self.assertContains(resp, "Follow requested", count=2)
        # Only the bar's count, asked in view and from a background tab — the
        # same on every page, whoever is looking at whatever. Two rows waiting
        # must not be two more. (The search field's trigger answers typing,
        # and polls nothing.)
        polls = re.findall(r'hx-trigger="[^"]*every ', resp.content.decode())
        self.assertEqual(len(polls), 2)
        self.assertNotContains(resp, 'hx-trigger="every 5s"')

    # --- privacy and cost ----------------------------------------------------

    def test_a_member_who_left_the_fediverse_shows_nobody(self):
        profile = self.alice.userprofile
        profile.fedi_enabled = False
        profile.save()
        self.assertEqual(self.client.get(self.following_url).status_code, 404)

    def test_a_member_who_left_the_fediverse_keeps_their_own_list(self):
        profile = self.alice.userprofile
        profile.fedi_enabled = False
        profile.save()
        self.client.force_login(self.alice)
        self.assertEqual(self.client.get(self.following_url).status_code, 200)

    def test_a_longer_list_does_not_cost_more_queries(self):
        self.client.force_login(self.alice)
        self._follows(CHARLIE)
        self._follows(DANA)
        # Once before counting, so that what a first page reads and then keeps
        # (the running announcements) is not counted against the shorter list.
        self.client.get(self.following_url)
        with CaptureQueriesContext(connection) as short:
            self.client.get(self.following_url)
        for index in range(8):
            self._follows(f"https://remote.example/users/extra{index}")
        # Once more for the same reason: the first sight of an account never
        # looked up asks after it, and only the first.
        self.client.get(self.following_url)
        with CaptureQueriesContext(connection) as long:
            self.client.get(self.following_url)
        self.assertEqual(len(long), len(short))
