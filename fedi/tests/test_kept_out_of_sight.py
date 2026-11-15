"""What a member no longer sees of an account they blocked or muted, or that blocked them."""

import uuid
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from fedi.models import (
    FediActivity,
    FediBlock,
    FediBoost,
    FediFollowing,
    FediRemoteActivity,
    FediRemoteActor,
    FediRemoteReview,
    FediReply,
)
from fedi.selectors import posts_held, readable_posts, strips_for
from fedi.services.blocks import block, mute
from lists.models import List
from movies.models import Watched
from movies.selectors import federated_reviews, movie_reviews
from movies.tests.test_logging import complete_movie
from notifications.tests.harness import a_member
from tv.models import FediRemoteTvReview, TvShow, TvWatch
from tv.selectors import remote_reviews, subject_reviews

PUBLIC = "https://www.w3.org/ns/activitystreams#Public"
CAROL = "https://peer.example/users/carol"
DAN = "https://peer.example/users/dan"


def about_a_film():
    return [{"type": "Movie", "name": "Gladiator (2000)", "href": "https://example.com/movies/1"}]


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class KeptOutOfSightTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.alice = a_member("alice")
        cls.bob = a_member("bob")
        cls.actor = cls.alice.fediactor
        cls.carol = FediRemoteActor.objects.create(
            id=CAROL, username="carol", host="peer.example", is_moviebuff=True
        )
        cls.dan = FediRemoteActor.objects.create(
            id=DAN, username="dan", host="peer.example", is_moviebuff=True
        )

    def setUp(self):
        self.client.force_login(self.alice)

    def written_here(self, user):
        note_id = f"https://example.com/notes/{uuid.uuid4()}"
        payload = {
            "id": f"https://example.com/activities/{uuid.uuid4()}",
            "type": "Create",
            "actor": user.fediactor.actor_id,
            "object": {"id": note_id, "type": "Note", "content": "…", "tag": about_a_film()},
        }
        FediActivity.objects.create(
            actor=user.fediactor, ap_id=payload["id"], type="Create", payload=payload
        )
        return note_id

    def from_a_peer(self, peer):
        note_id = f"https://peer.example/notes/{uuid.uuid4()}"
        activity_id = f"https://peer.example/act/{uuid.uuid4()}"
        FediRemoteActivity.objects.create(
            remote_actor=peer,
            ap_id=activity_id,
            type="Create",
            object_id=note_id,
            payload={
                "id": activity_id,
                "type": "Create",
                "actor": peer.id,
                "object": {
                    "id": note_id,
                    "type": "Note",
                    "content": "…",
                    "attributedTo": peer.id,
                    "to": [PUBLIC],
                    "tag": about_a_film(),
                },
            },
        )
        return note_id

    def page(self, name):
        return self.client.get(reverse(name)).content.decode()

    @staticmethod
    def card(note_id):
        return f'data-item-key="{note_id}"'

    def test_the_feeds_leave_out_whoever_the_reader_blocked_or_muted(self):
        blocked = self.written_here(self.bob)
        muted = self.from_a_peer(self.carol)
        heard = self.from_a_peer(self.dan)
        block(self.actor, self.bob.fediactor.actor_id)
        mute(self.actor, CAROL)

        network = self.page("network_timeline")

        self.assertNotIn(self.card(blocked), network)
        self.assertNotIn(self.card(muted), network)
        self.assertIn(self.card(heard), network)
        self.assertNotIn(self.card(blocked), self.page("local_timeline"))

    def test_an_account_that_blocked_the_reader_is_out_of_their_feeds_too(self):
        theirs = self.from_a_peer(self.carol)
        FediBlock.objects.create(actor=self.actor, remote_actor_id=CAROL)

        self.assertNotIn(self.card(theirs), self.page("network_timeline"))

    def test_somebody_else_still_sees_them(self):
        blocked = self.written_here(self.bob)
        block(self.actor, self.bob.fediactor.actor_id)
        self.client.logout()

        self.assertIn(self.card(blocked), self.page("network_timeline"))

    def test_across_a_block_a_member_s_page_shows_the_other_side_nothing(self):
        theirs = self.written_here(self.bob)
        ours = self.written_here(self.alice)
        bob_list = List.objects.create(owner=self.bob, title="Bob picks", visibility="public")
        bob_page = reverse("actor", args=["bob"])
        self.assertIn(self.card(theirs), self.client.get(bob_page).content.decode())

        block(self.actor, self.bob.fediactor.actor_id)

        for tab in ("activity", "watched", "lists"):
            with self.subTest(tab=tab):
                page = self.client.get(bob_page, {"tab": tab}).content.decode()
                self.assertNotIn(self.card(theirs), page)
                self.assertNotIn(bob_list.title, page)
                self.assertIn("while a block stands between you", page)
        self.client.force_login(self.bob)
        page = self.client.get(reverse("actor", args=["alice"])).content.decode()
        self.assertNotIn(self.card(ours), page)
        self.assertIn("This account blocked you", page)
        self.assertNotIn(f'{reverse("follow_user", args=["alice"])}"', page)

    def test_across_a_block_a_member_s_posts_and_lists_open_to_neither(self):
        theirs = self.written_here(self.bob)
        ours = self.written_here(self.alice)
        bob_list = List.objects.create(owner=self.bob, title="Bob picks", visibility="public")
        bobs = reverse("note_object", args=[theirs.rsplit("/", 1)[1]])
        alices = reverse("note_object", args=[ours.rsplit("/", 1)[1]])
        listed = reverse("list_detail", args=[bob_list.pk])
        self.assertEqual(self.client.get(bobs).status_code, 200)
        self.assertEqual(self.client.get(listed).status_code, 200)

        block(self.actor, self.bob.fediactor.actor_id)

        self.assertEqual(self.client.get(bobs).status_code, 404)
        self.assertEqual(self.client.get(listed).status_code, 404)
        self.client.force_login(self.bob)
        self.assertEqual(self.client.get(alices).status_code, 404)
        self.assertEqual(self.client.get(bobs).status_code, 200)

    def test_across_a_block_a_peer_s_post_is_not_drawn_above_an_answer_to_it(self):
        theirs = self.from_a_peer(self.carol)
        self.assertTrue(readable_posts(FediRemoteActivity.objects.all(), self.alice).exists())

        with patch("fedi.tasks.send_to_actor.delay"), self.captureOnCommitCallbacks(execute=True):
            block(self.actor, CAROL)

        held = readable_posts(FediRemoteActivity.objects.all(), self.alice)
        self.assertFalse(held.filter(object_id=theirs).exists())
        self.assertTrue(readable_posts(FediRemoteActivity.objects.all(), self.bob).exists())

    def test_across_a_block_a_peer_s_page_and_posts_show_nothing(self):
        theirs = self.from_a_peer(self.carol)
        profile = reverse("remote_profile", args=["peer.example", "carol"])
        held = FediRemoteActivity.objects.get(object_id=theirs)
        self.assertIn(self.card(theirs), self.client.get(profile).content.decode())

        with patch("fedi.tasks.send_to_actor.delay"), self.captureOnCommitCallbacks(execute=True):
            block(self.actor, CAROL)

        page = self.client.get(profile, {"tab": "watched"}).content.decode()
        self.assertNotIn(self.card(theirs), page)
        self.assertIn("while a block stands between you", page)
        self.assertEqual(self.client.get(reverse("remote_note", args=[held.pk])).status_code, 404)

    def test_a_peer_that_blocked_the_reader_is_said_to_have(self):
        FediBlock.objects.create(actor=self.actor, remote_actor_id=CAROL)

        page = self.client.get(reverse("remote_profile", args=["peer.example", "carol"]))

        self.assertContains(page, "This account blocked you")

    def test_a_boost_of_a_muted_account_is_left_out(self):
        FediFollowing.objects.create(
            actor=self.actor, remote_actor_id=DAN, state=FediFollowing.ACCEPTED
        )
        passed_on = self.from_a_peer(self.carol)
        FediBoost.objects.create(
            ap_id=f"{DAN}/boosts/1",
            booster=self.dan,
            activity=FediRemoteActivity.objects.get(object_id=passed_on),
        )
        self.assertIn(self.card(passed_on), self.page("subscribed_timeline"))

        mute(self.actor, CAROL)

        self.assertNotIn(self.card(passed_on), self.page("subscribed_timeline"))

    def test_an_answer_by_a_muted_account_is_not_read_under_a_post(self):
        note_id = self.written_here(self.alice)
        FediReply.objects.create(
            parent_note_id=note_id,
            ap_id=f"{CAROL}/notes/1",
            author_actor_id=CAROL,
            content_html="<p>…</p>",
            published=timezone.now(),
            audience="public",
        )
        mute(self.actor, CAROL)

        self.assertFalse(FediReply.objects.readable_by(self.actor).exists())
        self.assertTrue(FediReply.objects.readable_by(self.bob.fediactor).exists())

    def test_with_federation_off_a_muted_account_s_answers_are_still_not_read(self):
        note_id = self.written_here(self.bob)
        FediReply.objects.create(
            parent_note_id=note_id,
            ap_id=f"{CAROL}/notes/1",
            author_actor_id=CAROL,
            content_html="<p>Carol was here</p>",
            published=timezone.now(),
            audience="public",
        )
        bob_page = reverse("actor", args=["bob"])
        self.assertIn("Carol was here", self.client.get(bob_page).content.decode())
        mute(self.actor, CAROL)
        profile = self.alice.userprofile
        profile.fedi_enabled = False
        profile.save()

        self.assertNotIn("Carol was here", self.client.get(bob_page).content.decode())

    def carol_answers(self, note_id):
        return FediReply.objects.create(
            parent_note_id=note_id,
            ap_id=f"{CAROL}/notes/1",
            author_actor_id=CAROL,
            content_html="<p>Carol was here</p>",
            raw={
                "id": f"{CAROL}/notes/1",
                "type": "Note",
                "attributedTo": CAROL,
                "inReplyTo": note_id,
                "content": "<p>Carol was here</p>",
                "to": [PUBLIC],
            },
            published=timezone.now(),
            audience="public",
        )

    def federation_off(self):
        profile = self.alice.userprofile
        profile.fedi_enabled = False
        profile.save()

    def test_with_federation_off_an_answer_is_read_but_offers_nothing_to_do(self):
        self.carol_answers(self.written_here(self.bob))
        self.federation_off()

        page = self.client.get(reverse("actor", args=["bob"])).content.decode()

        self.assertIn("Carol was here", page)
        self.assertNotIn(f'name="note_id" value="{CAROL}/notes/1"', page)

    def test_with_federation_off_a_kept_account_s_page_lists_none_of_its_answers(self):
        self.carol_answers(self.written_here(self.bob))
        carol_page = reverse("remote_profile", args=["peer.example", "carol"])
        self.assertIn("Carol was here", self.client.get(carol_page).content.decode())
        self.federation_off()

        for keep in (mute, block):
            with self.subTest(keep=keep.__name__):
                with patch("fedi.tasks.send_to_actor.delay"):
                    keep(self.actor, CAROL)
                self.assertNotIn("Carol was here", self.client.get(carol_page).content.decode())

    def test_a_count_of_answers_is_read_as_the_member_and_offered_as_nobody(self):
        note_id = self.written_here(self.bob)
        self.carol_answers(note_id)
        mute(self.actor, CAROL)

        strip = strips_for([note_id], None, reader=self.actor)[note_id]

        self.assertEqual(strip["replies"], 0)
        self.assertEqual(strips_for([note_id], None)[note_id]["replies"], 1)

    def test_the_post_an_answer_answers_is_not_named_across_a_block(self):
        theirs = self.written_here(self.bob)
        self.assertIn(theirs, posts_held([theirs], reader=self.alice))

        block(self.actor, self.bob.fediactor.actor_id)

        self.assertEqual(posts_held([theirs], reader=self.alice), {})
        self.assertIn(theirs, posts_held([theirs], reader=None))

    def test_a_film_s_reviews_leave_out_whoever_the_reader_keeps_away(self):
        movie = complete_movie()
        Watched.objects.create(
            user=self.bob, movie=movie, watched_date=timezone.now(), review="Blistering."
        )
        FediRemoteReview.objects.create(
            ap_id=f"{CAROL}/notes/2",
            remote_actor=self.carol,
            movie=movie,
            review="Loud.",
            audience="public",
        )
        block(self.actor, self.bob.fediactor.actor_id)
        mute(self.actor, CAROL)

        self.assertEqual(movie_reviews(movie, viewer=self.alice).count(), 0)
        self.assertEqual(federated_reviews(movie, viewer=self.alice).count(), 0)
        self.assertEqual(movie_reviews(movie, viewer=None).count(), 1)
        self.assertEqual(federated_reviews(movie, viewer=None).count(), 1)

    def test_a_series_reviews_leave_them_out_too(self):
        show = TvShow.objects.create(tmdb_id=2, title="Severance")
        TvWatch.objects.create(
            user=self.bob, show=show, watched_date=timezone.now(), review="Cold."
        )
        FediRemoteTvReview.objects.create(
            ap_id=f"{CAROL}/notes/tv1",
            remote_actor=self.carol,
            show=show,
            review="Slow.",
            audience="public",
        )
        block(self.actor, self.bob.fediactor.actor_id)
        mute(self.actor, CAROL)

        self.assertEqual(subject_reviews(show, viewer=self.alice).count(), 0)
        self.assertEqual(remote_reviews(show, viewer=self.alice).count(), 0)
        self.assertEqual(subject_reviews(show, viewer=None).count(), 1)
        self.assertEqual(remote_reviews(show, viewer=None).count(), 1)


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class BlockPagesTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.alice = a_member("alice")
        cls.actor = cls.alice.fediactor
        FediRemoteActor.objects.create(id=CAROL, username="carol", host="peer.example")
        cls.profile = reverse("remote_profile", args=["peer.example", "carol"])

    def setUp(self):
        self.client.force_login(self.alice)

    def test_an_account_s_page_offers_to_mute_and_to_block(self):
        page = self.client.get(self.profile).content.decode()

        self.assertIn(reverse("mute_account"), page)
        self.assertIn(reverse("block_account"), page)

    def test_blocking_asks_first_and_then_blocks(self):
        asked = self.client.get(reverse("block_account"), {"account": CAROL, "next": self.profile})

        self.assertContains(asked, "@carol@peer.example")
        self.assertFalse(self.actor.blocks.exists())

        done = self.client.post(reverse("block_account"), {"account": CAROL, "next": self.profile})

        self.assertRedirects(done, self.profile, fetch_redirect_response=False)
        self.assertTrue(self.actor.blocks.filter(remote_actor_id=CAROL).exists())
        page = self.client.get(self.profile).content.decode()
        self.assertIn(reverse("unblock_account"), page)
        self.assertNotIn(reverse("follow_remote", args=["peer.example", "carol"]), page)
        # Blocked, it can still be reported; muting it would change nothing.
        self.assertIn(reverse("report_account"), page)
        self.assertNotIn(reverse("mute_account"), page)

    def test_an_account_this_server_never_heard_of_is_refused(self):
        response = self.client.post(
            reverse("mute_account"), {"account": "https://elsewhere.example/users/x"}
        )

        self.assertEqual(response.status_code, 404)
        self.assertFalse(self.actor.mutes.exists())

    def test_undoing_takes_a_post(self):
        self.assertEqual(self.client.get(reverse("unblock_account")).status_code, 405)
        self.assertEqual(self.client.get(reverse("unmute_account")).status_code, 405)

    def test_a_visitor_is_sent_to_sign_in(self):
        self.client.logout()

        response = self.client.post(reverse("mute_account"), {"account": CAROL})

        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse("login"), response["Location"])

    def test_settings_list_what_was_blocked_and_muted_and_take_each_back(self):
        # A face of her own, so the stand-in can only be the one on the row.
        self.alice.userprofile.avatar_url = "https://example.com/alice.png"
        self.alice.userprofile.save()
        mute(self.actor, CAROL)
        settings_page = f"{reverse('settings')}?tab=blocks"

        listed = self.client.get(settings_page)
        self.assertContains(listed, "@carol@peer.example")
        # No picture, and the row keeps its shape all the same.
        self.assertContains(listed, 'src="/static/img/avatar-fediverse.svg"')

        self.client.post(reverse("unmute_account"), {"account": CAROL, "next": settings_page})

        self.assertFalse(self.actor.mutes.exists())

    def test_an_account_gone_since_can_still_be_let_go_of(self):
        mute(self.actor, CAROL)
        with patch("fedi.tasks.send_to_actor.delay"), self.captureOnCommitCallbacks(execute=True):
            block(self.actor, CAROL)
        FediRemoteActor.objects.filter(id=CAROL).delete()

        with patch("fedi.tasks.send_to_actor.delay"), self.captureOnCommitCallbacks(execute=True):
            unblocked = self.client.post(reverse("unblock_account"), {"account": CAROL})
            unmuted = self.client.post(reverse("unmute_account"), {"account": CAROL})

        self.assertEqual((unblocked.status_code, unmuted.status_code), (302, 302))
        self.assertFalse(self.actor.blocks.exists())
        self.assertFalse(self.actor.mutes.exists())
