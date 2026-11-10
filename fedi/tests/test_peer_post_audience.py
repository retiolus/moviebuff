"""A peer's post is read here by whoever it was written for, and nobody else.

A post held here reached this server for somebody: everyone, the author's
followers, or the accounts it names. The page of the account and the page of
the post showed every one of them to anyone who opened it, a stranger with no
account here included.
"""

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from fedi.audience import audience_of, carrying_addressing, delivered_to, reach_of
from fedi.models import FediFollowing, FediRemoteActivity, FediRemoteActor
from fedi.shelves import peer_shelves
from fedi.utils_actor import ensure_activitypub_identity
from moviebuff.shelves import WATCHED
from movies.models import Movie

PEER = "https://peer.example/users/bob"
PUBLIC = "https://www.w3.org/ns/activitystreams#Public"
FOLLOWERS = f"{PEER}/followers"


class AudienceOfTests(SimpleTestCase):
    def post(self, to=(), cc=()):
        return {"type": "Create", "object": {"type": "Note", "to": list(to), "cc": list(cc)}}

    def test_public_named_in_to_is_public(self):
        self.assertEqual(audience_of(self.post(to=[PUBLIC])), "public")

    def test_unlisted_is_public_outside_the_timelines(self):
        self.assertEqual(audience_of(self.post(to=[FOLLOWERS], cc=[PUBLIC])), "public")

    def test_the_author_s_followers_alone_are_followers(self):
        self.assertEqual(audience_of(self.post(to=[FOLLOWERS])), "followers")

    def test_accounts_named_one_by_one_are_direct(self):
        self.assertEqual(audience_of(self.post(to=["https://example.com/users/alice"])), "direct")

    def test_a_post_naming_nobody_was_read_as_anyone_may(self):
        self.assertEqual(audience_of({"type": "Create", "object": {"type": "Note"}}), "public")


class AddressingCarriedTests(SimpleTestCase):
    MEMBER = "https://example.com/users/alice"

    def test_a_bare_note_is_addressed_as_the_activity_carrying_it(self):
        carried = carrying_addressing({"to": [FOLLOWERS]}, {"type": "Note"})

        self.assertEqual(audience_of({"object": carried}), "followers")

    def test_a_note_naming_its_own_readers_keeps_them(self):
        note = {"type": "Note", "to": [PUBLIC]}

        self.assertIs(carrying_addressing({"to": [FOLLOWERS]}, note), note)

    def test_a_post_delivered_naming_nobody_is_for_whoever_it_reached(self):
        reached = delivered_to({"type": "Create", "object": {}}, self.MEMBER)

        self.assertEqual(reached["bto"], [self.MEMBER])
        self.assertEqual(audience_of(reached), "direct")

    def test_beside_whoever_an_earlier_copy_reached(self):
        reached = delivered_to(
            {"type": "Create"}, self.MEMBER, held={"https://example.com/users/b"}
        )

        self.assertEqual(
            reached["bto"], ["https://example.com/users/alice", "https://example.com/users/b"]
        )

    def test_a_post_naming_somebody_is_left_as_it_came(self):
        post = {"type": "Create", "to": [PUBLIC]}

        self.assertIs(delivered_to(post, self.MEMBER), post)

    def test_unlisted_is_labelled_apart_from_public(self):
        self.assertEqual(reach_of("public", listed=True), "public")
        self.assertEqual(reach_of("public", listed=False), "unlisted")
        self.assertEqual(reach_of("followers", listed=False), "followers")
        self.assertEqual(reach_of("direct", listed=False), "direct")


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class PeerPostAudienceTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.peer = FediRemoteActor.objects.create(
            id=PEER, username="bob", display_name="Bob", host="peer.example", is_moviebuff=True
        )
        User = get_user_model()
        cls.follower = User.objects.create_user("alice", password="pwd")
        ensure_activitypub_identity(cls.follower, expose=True)
        FediFollowing.objects.create(
            actor=cls.follower.fediactor, remote_actor_id=PEER, state=FediFollowing.ACCEPTED
        )
        cls.stranger = User.objects.create_user("carol", password="pwd")
        ensure_activitypub_identity(cls.stranger, expose=True)
        cls.movie = Movie.objects.create(tmdb_id=1, title="Gladiator")
        cls.counter = 0

    def post(self, content, *, to, cc=()):
        self.counter += 1
        ap_id = f"{PEER}/act/{self.counter}"
        return FediRemoteActivity.objects.create(
            remote_actor=self.peer,
            ap_id=ap_id,
            type="Create",
            payload={
                "id": ap_id,
                "type": "Create",
                "actor": PEER,
                "object": {
                    "id": f"{PEER}/notes/{self.counter}",
                    "type": "Note",
                    "attributedTo": PEER,
                    "content": content,
                    "to": list(to),
                    "cc": list(cc),
                    "movieAction": "watched",
                    "movie": {"tmdb_id": self.movie.tmdb_id},
                },
            },
        )

    @staticmethod
    def card(row):
        return f'data-item-key="{row.object_id}"'

    def profile(self, user=None):
        if user:
            self.client.force_login(user)
        return self.client.get(reverse("remote_profile", args=["peer.example", "bob"]))

    def post_page(self, row, user=None):
        if user:
            self.client.force_login(user)
        return self.client.get(reverse("remote_note", args=[row.pk]))

    def test_a_public_post_is_on_the_author_s_page_for_anyone(self):
        row = self.post("for everyone", to=[PUBLIC])

        self.assertContains(self.profile(), self.card(row))

    def test_a_post_for_followers_is_not_on_the_author_s_page_for_a_guest(self):
        row = self.post("for my followers", to=[FOLLOWERS])

        self.assertNotContains(self.profile(), self.card(row))

    def test_nor_for_a_member_who_does_not_follow_them(self):
        row = self.post("for my followers", to=[FOLLOWERS])

        self.assertNotContains(self.profile(self.stranger), self.card(row))

    def test_a_member_who_follows_them_reads_it_there(self):
        row = self.post("for my followers", to=[FOLLOWERS])

        self.assertContains(self.profile(self.follower), self.card(row))

    def test_a_post_for_followers_does_not_open_for_a_guest(self):
        row = self.post("for my followers", to=[FOLLOWERS])

        self.assertEqual(self.post_page(row).status_code, 404)

    def test_it_opens_for_a_follower(self):
        row = self.post("for my followers", to=[FOLLOWERS])

        self.assertEqual(self.post_page(row, self.follower).status_code, 200)

    def test_a_direct_post_opens_only_for_whoever_it_names(self):
        row = self.post("just for you", to=[self.stranger.fediactor.actor_id])

        self.assertEqual(self.post_page(row, self.follower).status_code, 404)
        self.client.logout()
        self.assertEqual(self.post_page(row, self.stranger).status_code, 200)

    def test_a_direct_post_is_on_nobody_s_view_of_the_author_s_page(self):
        row = self.post("just for you", to=[self.stranger.fediactor.actor_id])

        self.assertNotContains(self.profile(self.follower), self.card(row))

    def test_a_viewing_for_followers_is_on_no_shelf_a_stranger_sees(self):
        self.post("watched", to=[FOLLOWERS])

        self.assertEqual(peer_shelves(self.peer)[WATCHED], [])
        self.assertEqual(
            [card["title"] for card in peer_shelves(self.peer, ("public", "followers"))[WATCHED]],
            ["Gladiator"],
        )

    def test_an_unlisted_post_is_on_the_author_s_page(self):
        row = self.post("unlisted", to=[FOLLOWERS], cc=[PUBLIC])

        self.assertContains(self.profile(), self.card(row))
